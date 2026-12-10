"""Durable live-account snapshots and idempotent trade delivery."""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time

import requests
from .api import positions_pagewalk
from .http import http_session
from .license import LicenseError, _TemporaryLicenseError


METRICS_URL = os.environ.get(
    "CRYPTOCARTEL_METRICS_URL", "https://cryptocartel.trade/api/robot/metrics"
)

_SKIP_REASON_CODES={
    # Keep the legacy capitalization while accepting the lowercase display
    # string used by current builds.
    "No sell offers in the order book":"empty_book",
    "no sell offers in the order book":"empty_book",
    "Not enough sell volume under the price limit":"insufficient_ask_depth",
    "Not enough sell volume at the allowed price":"insufficient_ask_depth",
    "не хватает объёма предложений продавцов по допустимой цене":"insufficient_ask_depth",
    "Bid–ask spread is above the allowed limit":"spread",
    "Order book is inconsistent":"crossed_book",
    "Order book is stale":"stale_book",
    "Market data is unavailable":"unavailable",
    "Could not verify the complete market basket":"event_incomplete",
    "Market basket proportions do not match":"event_ratio_mismatch",
    "Not enough available balance for the full basket":"event_balance",
    "Available balance is below the required reserve":"event_cash_reserve",
    "Order is below the exchange minimum":"event_minimum",
    "Trader position is not confirmed in the latest snapshot":"source_snapshot_no_event_positions",
    "Trader position could not be matched safely to a market":"source_positions_blocked",
}


def event_id(*parts):
    value="|".join(str(part) for part in parts)
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class TelemetryPublisher:
    """Posts one current account snapshot plus pending journaled events."""

    def __init__(self, store, license_guard, gateway):
        self.store=store
        self.guard=license_guard
        # Keep telemetry reads off the trading API's request scheduler.
        from .api import PublicAPI
        self.api=PublicAPI()
        self.session=http_session()
        self.gateway=gateway
        self.last_sent=0.
        self.interval=20.
        self.in_flight=False
        self.lock=threading.Lock()
        self._idle=threading.Condition(self.lock)
        self.reset_pending=False
        self.history_reset_pending=False
        self.on_generation=None
        self.ack_pending=[]
        self._inventory_cache={}
        self._inventory_cache_seconds=35.
        self.error_logger=lambda message:logging.getLogger("cartel.live").warning(message)
        self.info_logger=logging.getLogger("cartel.live").info
        self._last_failure_signature=None
        self._last_failure_at=0.

    @staticmethod
    def _exception_names(exc):
        names=[];seen=set();pending=[exc]
        while pending:
            item=pending.pop()
            if item is None or id(item) in seen:continue
            seen.add(id(item));names.append(type(item).__name__)
            pending.extend((getattr(item,"__cause__",None),getattr(item,"__context__",None)))
        return names

    @classmethod
    def _connection_kind(cls,exc):
        names=set(cls._exception_names(exc))
        text=str(exc).lower()
        for name in ("ProxyError","ConnectTimeout","ReadTimeout","SSLError",
                     "NameResolutionError","NewConnectionError","ConnectionError"):
            if name.lower() in text:names.add(name)
        if "ProxyError" in names:return "proxy connection failure","proxy connection failed"
        if "ConnectTimeout" in names:return "connection timeout","connection timed out"
        if "ReadTimeout" in names:return "response timeout","server response timed out"
        if "SSLError" in names:return "TLS connection failure","TLS/SSL connection failed"
        if names.intersection({"NameResolutionError","NewConnectionError","ConnectionError"}):
            return "network connection failure","network connection failed"
        if isinstance(exc,requests.exceptions.RequestException):
            return "network request failure","network request failed"
        return None,None

    def _report_failure(self,category,detail,english,russian,*,queued=0):
        if category in {"connection","snapshot_connection"}:
            message=self._localized_status(
                "NETWORK: Temporary connection error",
                "NETWORK: временная ошибка соединения")
        else:
            message=self._localized_status(english,russian)
        self._set_runtime_status(message)
        signature=f"{category}|{detail}"
        now=time.time()
        if (signature!=getattr(self,"_last_failure_signature",None) or
                now-getattr(self,"_last_failure_at",0)>=60):
            getattr(self,"error_logger",lambda _:None)(
                f"TELEMETRY {category} | {detail} | queuedEvents={queued}")
            self._last_failure_signature=signature
            self._last_failure_at=now

    @staticmethod
    def _safe_snapshot_error(error):
        known={
            "wallet unavailable":"wallet_unavailable",
            "exchange cash balance is unavailable or stale":"cash_unavailable_or_stale",
            "exchange portfolio value is unavailable or stale":"portfolio_unavailable_or_stale",
            "exchange returned a position without stable identifiers":"position_missing_identifiers",
            "exchange returned an unpriced open position":"position_unpriced",
        }
        if isinstance(error,str):
            kind,connection=TelemetryPublisher._connection_kind(error)
            if connection:return f"{kind} ({connection})"
            for message,code in known.items():
                if message in error:return code
            return "snapshot_error"
        kind,connection=TelemetryPublisher._connection_kind(error)
        if connection:return f"{kind} ({type(error).__name__})"
        return known.get(str(error),type(error).__name__)

    @staticmethod
    def _number(value):
        try:
            result=float(value)
            return result if result>=0 and result<1e15 else None
        except (TypeError,ValueError,OverflowError):
            return None

    def _inventory(self, token_id):
        """Return a recent authoritative CLOB token balance for unknown holdings."""
        now=time.time()
        cached=self._inventory_cache.get(token_id)
        if cached and now-cached[0]<self._inventory_cache_seconds:return cached[1]
        amount=self._number(self.gateway.inventory(token_id))
        if amount is None:raise ValueError("exchange returned an invalid token balance")
        self._inventory_cache[token_id]=(now,amount)
        return amount

    @staticmethod
    def _position_rows(state):
        positions=state.get("positions",{})
        if isinstance(positions,dict):return list(positions.values())
        if isinstance(positions,list):return positions
        return []

    @staticmethod
    def _api_position_terminal(row):
        """Treat resolved/redeemable rows as history, not current holdings."""
        status=str(row.get("status") or "").strip().upper()
        terminal_status=status in {"ARCHIVED","CLOSED","RESOLVED","REDEEMABLE","SETTLED"}
        archived=row.get("archived") is True or str(row.get("archived") or "").strip().lower() in ("true","1")
        redeemable=row.get("redeemable") is True or str(row.get("redeemable") or "").strip().lower() in ("true","1")
        return terminal_status or archived or redeemable

    @staticmethod
    def _market_metadata(row):
        market_id=str(row.get("conditionId") or row.get("condition_id") or "").strip()
        slug=str(row.get("event_slug") or row.get("eventSlug") or row.get("slug") or "").strip()
        return {
            "marketId":market_id,
            "market":str(row.get("title") or row.get("market") or ""),
            "marketUrl":("https://polymarket.com/event/"+slug) if slug else "",
            "outcome":str(row.get("outcome") or ""),
        }

    @staticmethod
    def _local_mark(position, fallback):
        # Match the terminal's current-PNL quote selection: use the live bid
        # when fresh and its last known bid while the quote is unavailable.
        status=str(position.get("quote_status") or "ok")
        mark=(position.get("last_quote_bid") if status in ("stale","error","unavailable")
              else position.get("bid"))
        mark=TelemetryPublisher._number(mark)
        return fallback if mark is None else mark

    def snapshot(self, account_state):
        now=time.time()
        cash=self._number(account_state.get("cash"))
        portfolio=self._number(account_state.get("portfolio"))
        cash_at=float(account_state.get("cashAt") or 0)
        value_at=float(account_state.get("portfolioAt") or 0)
        if not getattr(self.gateway,"wallet",None):
            raise ValueError("wallet unavailable")
        if cash is None or now-cash_at>45:
            raise ValueError("exchange cash balance is unavailable or stale")
        if portfolio is None or now-value_at>150:
            raise ValueError("exchange portfolio value is unavailable or stale")

        # Data API can retain archived positions for a long time. Request only
        # current OPEN rows here; trading's hedge checks use the broader
        # include_archived view independently. Prefer the bot's confirmed
        # ledger for positions it tracks, omit terminal ledger entries, and
        # verify untracked API rows against CLOB token balances.
        # This avoids both stale ghost positions and hiding real wallet assets.
        # Telemetry only needs raw holdings. PublicAPI.positions() also expands
        # event metadata for trading/hedge checks, which can issue hundreds of
        # slow Gamma requests for large wallets. Likewise, asking the CLOB for
        # each token balance one by one can take several minutes. Use the
        # positive size returned by the OPEN positions endpoint; only fall back
        # to a CLOB balance lookup if that row omits its size.
        rows=positions_pagewalk(self.api,self.gateway.wallet,'OPEN',200,include_archived=False)
        local_rows=self._position_rows(self.store.state)
        local_by_token={}
        closed_tokens=set()
        for local in local_rows:
            token=str(local.get("token") or "").strip()
            if not token:continue
            status=str(local.get("status") or "").lower()
            if status in ("sold","settled","closed","resolved","voided"):
                closed_tokens.add(token)
            elif status=="open":
                local_by_token[token]=local
                closed_tokens.discard(token)
        api_by_token={}
        for row in rows:
            token_id=str(row.get("asset") or row.get("token_id") or "").strip()
            if not token_id:
                raise ValueError("exchange returned a position without stable identifiers")
            # The Data API may return resolved claims with status=REDEEMABLE
            # even for OPEN + include_archived=false. Keep a locally tracked
            # open position authoritative until its normal reconciliation, but
            # do not report untracked terminal rows as current positions.
            if token_id not in local_by_token and self._api_position_terminal(row):
                continue
            api_by_token[token_id]=row
        positions=[]
        included=set()
        for token_id,row in api_by_token.items():
            if token_id in closed_tokens and token_id not in local_by_token:continue
            metadata=self._market_metadata(row)
            local=local_by_token.get(token_id)
            if local is not None:
                tokens=self._number(local.get("quantity"))
                average=self._number(local.get("avg_price"))
                api_mark=self._number(row.get("curPrice") or row.get("current_price"))
                mark=self._local_mark(local,api_mark)
            else:
                raw_size=row.get("current_size")
                if raw_size is None:raw_size=row.get("size")
                tokens=self._number(raw_size)
                if tokens is None:
                    tokens=self._inventory(token_id)
                average=self._number(row.get("avgPrice") or row.get("avg_price"))
                mark=self._number(row.get("curPrice") or row.get("current_price"))
                current=self._number(row.get("currentValue") or row.get("current_value"))
                if mark is None and current is not None and tokens>0:mark=current/tokens
            if tokens is None or tokens<=1e-8:continue
            if not metadata["marketId"] or average is None or mark is None:
                raise ValueError("exchange returned an unpriced open position")
            current=tokens*mark
            positions.append(dict(metadata,tokenId=token_id,tokens=tokens,
                averageEntryPrice=average,markPrice=mark,currentValue=current,
                unrealizedPnl=current-tokens*average))
            included.add(token_id)
        # A tracked open position can be absent from the slower Data API. Keep
        # it in the snapshot using the bot's confirmed remainder and quote.
        for token_id,local in local_by_token.items():
            if token_id in included:continue
            tokens=self._number(local.get("quantity"))
            average=self._number(local.get("avg_price"))
            mark=self._local_mark(local,None)
            metadata={
                "marketId":str(local.get("condition") or "").split("|",1)[0],
                "market":str(local.get("market") or local.get("title") or ""),
                "marketUrl":str(local.get("market_url") or ""),
                "outcome":str(local.get("outcome") or ""),
            }
            if tokens is None or tokens<=1e-8:continue
            if not metadata["marketId"] or average is None or mark is None:
                raise ValueError("exchange returned an unpriced open position")
            current=tokens*mark
            positions.append(dict(metadata,tokenId=token_id,tokens=tokens,
                averageEntryPrice=average,markPrice=mark,currentValue=current,
                unrealizedPnl=current-tokens*average))
        return {"snapshotAt":int(now),"account":{"portfolioValue":portfolio,"cash":cash,"currency":"USDC","funder":os.environ.get("POLYMARKET_FUNDER","").strip().lower()},"positions":positions}

    def publish(self, *, force=False, snapshot_error=None):
        now=time.time()
        commands=getattr(self.guard,"commands",[])
        server_reset_pending=any(isinstance(item,dict)
            and item.get("command")=="RESET"
            and item.get("instanceNo")==getattr(self.guard,"instance_no",None)
            for item in commands)
        with self.lock:
            acknowledgements=self.ack_pending
            self.ack_pending=[]
            busy=self.in_flight
            reset_pending=getattr(self,"reset_pending",False)
        if reset_pending or server_reset_pending:return False
        if acknowledgements:
            self.store.commit("TELEMETRY_ACK",{"eventIds":sorted(set(acknowledgements))})
        changed=bool(getattr(self.store,"telemetry_due",False))
        if busy or (not force and not changed and now-self.last_sent<self.interval):return False
        token=getattr(self.guard,"access_token",None)
        if not token:return False
        self.last_sent=now
        state=self.store.state
        queued=list(state.get("telemetry_events",[]))
        pending=[];discarded=[]
        # BUY/SELL journal entries are created only from confirmed LIVE_FILL
        # events. Add required statuses to entries persisted by older builds.
        # CLOSE is reserved for a confirmed market settlement. Older builds
        # also emitted it after ordinary sales; those have a matching SELL and
        # must be discarded rather than mislabelled as a settlement.
        for event in queued[:100]:
            kind=str(event.get("type","")).upper()
            if kind in ("BUY","SELL"):
                event.setdefault("executionStatus","filled")
            elif kind=="CLOSE":
                if event.get("executionStatus")=="settled" or event.get("result") in ("WIN","LOSS"):
                    event.setdefault("executionStatus","settled")
                else:
                    discarded.append(event.get("eventId"))
                    continue
            elif kind=="SKIPPED_BUY" and event.get("reasonCode")=="event_deferred":
                # Older builds sometimes queued a generic reason even though
                # ENTRY_WAIT retained the specific rejection. Repair the
                # durable event from that matching market/token diagnostic.
                market_id=str(event.get("marketId") or "")
                token_id=str(event.get("tokenId") or "")
                event_key=str(event.get("eventKey") or "")
                action=next((item for item in reversed(state.get("recent_actions",[]))
                    if item.get("kind")=="ENTRY_WAIT"
                    and item.get("event_key")==event_key
                    and str(item.get("condition") or "").split("|",1)[0]==market_id
                    and str(item.get("token") or "")==token_id
                    and item.get("skip_reason") in _SKIP_REASON_CODES),None)
                if action:
                    reason=action["skip_reason"]
                    code=_SKIP_REASON_CODES[reason]
                    repaired=dict(event,eventId=hashlib.sha256(
                        f"skipped-buy|{market_id}|{token_id}|{code}".encode()).hexdigest(),
                        reasonCode=code,reason=reason)
                    source_price=action.get("source_entry_price")
                    if isinstance(source_price,(int,float)) and 0<=source_price<=1:
                        repaired["price"]=source_price
                    self.store.commit("TELEMETRY_REPAIR_SKIP",{
                        "oldEventId":event.get("eventId"),"event":repaired})
                    event=repaired
                else:
                    discarded.append(event.get("eventId"))
                    continue
            elif kind=="SKIPPED_BUY" and event.get("price") is None:
                # Some older skip records omitted price when the entry had no
                # executable ask. Recover the source trader's real entry price
                # from the corresponding MARKET_FOUND record before sending.
                market_id=str(event.get("marketId") or "").split("|",1)[0]
                event_key=str(event.get("eventKey") or "")
                action=next((item for item in reversed(state.get("recent_actions",[]))
                    if item.get("kind") in ("MARKET_FOUND","ENTRY_WAIT")
                    and ((event_key and item.get("event_key")==event_key)
                         or (market_id and str(item.get("condition") or "").split("|",1)[0]==market_id))
                    and item.get("source_entry_price") is not None),None)
                try:
                    source_price=float(action["source_entry_price"]) if action else None
                except (TypeError,ValueError,OverflowError):
                    source_price=None
                if source_price is not None and 0<=source_price<=1:
                    repaired=dict(event,price=source_price)
                    self.store.commit("TELEMETRY_REPAIR_SKIP",{
                        "oldEventId":event.get("eventId"),"event":repaired})
                    event=repaired
            pending.append(event)
        discarded=[event_id for event_id in discarded if isinstance(event_id,str)]
        if discarded:
            # Remove invalid legacy notifications from durable state; any
            # corresponding confirmed SELL remains queued for delivery.
            self.store.commit("TELEMETRY_ACK",{"eventIds":sorted(set(discarded))})
        body={"instanceNo":self.guard.instance_no,"events":pending,
              "historyGeneration":int(getattr(self.guard,"history_generation",0))}
        with self.lock:
            history_reset=getattr(self,"history_reset_pending",False)
        if history_reset:body["historyReset"]=True
        account_state={"cash":state.get("cash"),"cashAt":state.get("cash_checked_at"),
                       "portfolio":state.get("account_portfolio_value"),
                       "portfolioAt":state.get("account_portfolio_checked_at")}
        self.store.telemetry_due=False
        with self.lock:
            # RESET can arrive while the event body is being prepared. Reserve
            # the send atomically with the reset gate so no stale body crosses
            # the boundary after the reset has begun.
            current_commands=getattr(self.guard,"commands",[])
            reset_now=any(isinstance(item,dict)
                and item.get("command")=="RESET"
                and item.get("instanceNo")==getattr(self.guard,"instance_no",None)
                for item in current_commands)
            if getattr(self,"reset_pending",False) or reset_now or self.in_flight:
                self.store.telemetry_due=True
                return False
            self.in_flight=True
        threading.Thread(target=self._send,args=(body,token,account_state,snapshot_error),
                         name="robot-telemetry",daemon=True).start()
        return True

    def _send(self, body, token, account_state, snapshot_error):
        queued=len(body.get("events",[]))
        info_logger=getattr(self,"info_logger",logging.getLogger("cartel.live").info)
        snapshot_started=time.monotonic()
        snapshot_problem=snapshot_error
        try:
            if snapshot_error:
                body["snapshotAt"]=int(time.time())
                body["snapshotError"]=self._safe_snapshot_error(snapshot_error)
            else:
                try:body.update(self.snapshot(account_state))
                except Exception as exc:
                    body["snapshotAt"]=int(time.time())
                    body["snapshotError"]=self._safe_snapshot_error(exc)
                    snapshot_problem=exc
            positions=body.get("positions") if isinstance(body.get("positions"),list) else []
            info_logger(
                "TELEMETRY snapshot | snapshotAt=%s positions=%d queuedEvents=%d buildSeconds=%.2f snapshotError=%s",
                body.get("snapshotAt"),len(positions),queued,
                time.monotonic()-snapshot_started,bool(body.get("snapshotError")))
            # Avoid sending a token near its 90-second expiry. The license
            # key is used only by the refresh endpoint; metrics receives the
            # short-lived access token, while config/ACK use the account key.
            expires_at=getattr(self.guard,"access_token_expires_at",None)
            if expires_at is not None and expires_at<=time.time()+15:
                info_logger("TELEMETRY token_refresh | stage=preflight | httpStatus=not_requested | errorCode=near_expiry | instanceNo=%s | historyGeneration=%s",
                            self.guard.instance_no,int(getattr(self.guard,"history_generation",0)))
                token=self.guard.refresh_access_token()
            # The license heartbeat can rotate this short-lived token after
            # publish() queues the background send. Read the current token at
            # send time, then renew and retry once if that token was rejected.
            current_token=getattr(self.guard,"access_token",None) or token
            headers={"Authorization":"Bearer "+current_token,"Accept":"application/json",
                     "Origin":METRICS_URL.split('/api/',1)[0]}
            transport=getattr(self,"session",requests)
            response=transport.post(METRICS_URL,json=body,headers=headers,timeout=(3,8))
            if response.status_code==401:
                code=self._response_error_code(response)
                info_logger("TELEMETRY response | stage=metrics_initial | httpStatus=401 | errorCode=%s | instanceNo=%s | historyGeneration=%s",
                            code or "unspecified",self.guard.instance_no,
                            int(getattr(self.guard,"history_generation",0)))
            if response.status_code==401:
                current_token=self.guard.refresh_access_token()
                headers["Authorization"]="Bearer "+current_token
                response=transport.post(METRICS_URL,json=body,headers=headers,timeout=(3,8))
                code=self._response_error_code(response) if response.status_code!=200 else None
                info_logger("TELEMETRY response | stage=metrics_retry | httpStatus=%s | errorCode=%s | instanceNo=%s | historyGeneration=%s",
                            response.status_code,code or "none",self.guard.instance_no,
                            int(getattr(self.guard,"history_generation",0)))
            if response.status_code==200:
                if snapshot_problem:
                    kind,connection=self._connection_kind(snapshot_problem)
                    if connection:
                        safe_detail=f"snapshot {kind} ({type(snapshot_problem).__name__})"
                        self._report_failure("snapshot_connection",safe_detail,
                            f"Telemetry snapshot connection problem: {connection}; snapshot not accepted",
                            f"Проблема соединения снимка телеметрии: {connection}; снимок не принят",
                            queued=queued)
                    else:
                        safe_error=self._safe_snapshot_error(snapshot_problem)
                        self._report_failure("snapshot_data",safe_error,
                            f"Telemetry snapshot unavailable ({safe_error}); trade events may still be delivered",
                            f"Снимок телеметрии недоступен ({safe_error}); события сделок могут быть отправлены",
                            queued=queued)
                else:
                    self._set_runtime_status("")
                try:result=response.json()
                except (ValueError,TypeError) as exc:
                    info_logger("TELEMETRY response | HTTP 200 | invalid JSON (%s)",type(exc).__name__)
                    self._report_failure("invalid_response",type(exc).__name__,
                        f"Telemetry server returned an invalid response ({type(exc).__name__})",
                        f"Сервер телеметрии вернул некорректный ответ ({type(exc).__name__})",
                        queued=queued)
                    return
                accepted=result.get("acceptedEventIds",[])
                accepted_ids=([event_id for event_id in accepted if isinstance(event_id,str)]
                              if isinstance(accepted,list) else [])
                response_summary={}
                for key in ("snapshotAccepted","accepted","rejected","code"):
                    value=result.get(key)
                    if isinstance(value,(bool,int,float)):
                        response_summary[key]=value
                    elif isinstance(value,str) and __import__('re').fullmatch(r'[A-Za-z0-9_.-]{1,80}',value):
                        response_summary[key]=value
                response_summary["acceptedEventIds"]=accepted_ids
                info_logger("TELEMETRY response | HTTP 200 | %s",response_summary)
                if not body.get("snapshotError") and isinstance(body.get("positions"),list):
                    positions={}
                    for position in body["positions"]:
                        key=(str(position.get("marketId") or "").split("|",1)[0],
                             str(position.get("tokenId") or ""))
                        if key[0] and key[1]:positions[key]=position
                    self.store.telemetry_position_snapshot={
                        "snapshotAt":body.get("snapshotAt"),
                        "positions":positions,
                        "unrealizedPnl":sum(float(position.get("unrealizedPnl") or 0)
                                            for position in body["positions"]),
                    }
                if isinstance(accepted,list):
                    with self.lock:self.ack_pending.extend(x for x in accepted_ids)
                generation=result.get("historyGeneration") if isinstance(result,dict) else None
                if generation is not None:
                    self.guard.update_history_generation(generation)
                    if self.on_generation:self.on_generation(generation)
                if body.get("historyReset") and result.get("snapshotAccepted") is True:
                    with self.lock:self.history_reset_pending=False
            else:
                hint=''
                safe_response={"httpStatus":response.status_code}
                try:
                    response_data=response.json()
                    error=(response_data.get('error') or response_data.get('code')
                           if isinstance(response_data,dict) else None)
                    if isinstance(error,dict):error=error.get('code')
                    if isinstance(error,str) and __import__('re').fullmatch(r'[A-Za-z0-9_.-]{1,80}',error):
                        # API errors are safe diagnostics; never print request headers or tokens.
                        hint='; '+''.join(ch for ch in error if ch.isprintable())[:160]
                        safe_response["errorCode"]=error
                except (ValueError,AttributeError):
                    pass
                info_logger("TELEMETRY response | %s",safe_response)
                if (response.status_code==409 and
                        safe_response.get("errorCode")=="HISTORY_GENERATION_MISMATCH"):
                    try:
                        refreshed=self.guard.refresh_instance_config()
                        generation=int(refreshed.get("historyGeneration",0))
                        self._discard_queued_events()
                        self.guard.update_history_generation(generation)
                        if self.on_generation:self.on_generation(generation)
                        info_logger("TELEMETRY generation refreshed | historyGeneration=%s; stale events discarded",
                                    generation)
                    except Exception as exc:
                        self._report_failure("generation_refresh",type(exc).__name__,
                            "Telemetry history generation refresh failed; stale events discarded",
                            "Не удалось обновить поколение истории телеметрии; старые события удалены",
                            queued=queued)
                        self._discard_queued_events()
                    return
                suffix=f"; {hint.lstrip('; ')}" if hint else ""
                if response.status_code==401:
                    detail=f"HTTP 401{suffix}"
                    english=f"Telemetry authorization rejected ({detail}); snapshot not accepted; {queued} events queued"
                    russian=f"Авторизация телеметрии отклонена ({detail}); снимок не принят; в очереди {queued} событий"
                    category="authorization_rejected"
                elif response.status_code==407:
                    detail=f"proxy authentication rejected (HTTP 407){suffix}"
                    english=f"Telemetry proxy connection rejected ({detail}); snapshot not accepted"
                    russian=f"Прокси отклонил соединение телеметрии ({detail}); снимок не принят"
                    category="proxy_rejected"
                elif response.status_code==429:
                    detail=f"HTTP 429{suffix}"
                    english=f"Telemetry rate limited ({detail}); snapshot not accepted; {queued} events queued"
                    russian=f"Телеметрия ограничена по частоте запросов ({detail}); снимок не принят; в очереди {queued} событий"
                    category="rate_limited"
                elif response.status_code in (502,503,504):
                    # Gateway/service-unavailable responses are transient
                    # connectivity failures from the robot's point of view.
                    # Keep the exact HTTP status in runtime.log, but show the
                    # same short NETWORK notice as other temporary outages.
                    detail=f"HTTP {response.status_code}{suffix}"
                    english="NETWORK: Temporary connection error"
                    russian="NETWORK: временная ошибка соединения"
                    category="connection"
                elif response.status_code>=500:
                    detail=f"HTTP {response.status_code}{suffix}"
                    english=f"Telemetry server error ({detail}); snapshot not accepted; {queued} events queued"
                    russian=f"Ошибка сервера телеметрии ({detail}); снимок не принят; в очереди {queued} событий"
                    category="server_rejected"
                else:
                    detail=f"HTTP {response.status_code}{suffix}"
                    english=f"Telemetry request rejected ({detail}); snapshot not accepted; {queued} events queued"
                    russian=f"Запрос телеметрии отклонён ({detail}); снимок не принят; в очереди {queued} событий"
                    category="request_rejected"
                self._report_failure(category,detail,english,russian,queued=queued)
        except requests.RequestException as exc:
            kind,connection=self._connection_kind(exc)
            if connection:
                detail=f"{kind} ({type(exc).__name__})"
                english=f"Telemetry connection problem: {connection} ({type(exc).__name__}); {queued} events queued"
                russian=f"Проблема соединения телеметрии: {connection} ({type(exc).__name__}); в очереди {queued} событий"
                self._report_failure("connection",detail,english,russian,queued=queued)
            else:
                detail=type(exc).__name__
                self._report_failure("request_failure",detail,
                    f"Telemetry request failed ({detail}); {queued} events queued",
                    f"Ошибка запроса телеметрии ({detail}); в очереди {queued} событий",queued=queued)
        except LicenseError as exc:
            detail=(f"stage={getattr(exc,'stage',None) or 'license_validate'} "
                    f"httpStatus={getattr(exc,'http_status',None) or 'unknown'} "
                    f"errorCode={getattr(exc,'error_code',None) or type(exc).__name__}")
            self._report_failure("license_refresh_rejected",detail,
                f"Telemetry token refresh rejected ({detail}); snapshot not accepted",
                f"Обновление токена телеметрии отклонено ({detail}); снимок не принят",
                queued=queued)
        except _TemporaryLicenseError as exc:
            detail=f"license_refresh {exc.label}"
            self._report_failure("connection",detail,
                "NETWORK: Temporary connection error",
                "NETWORK: временная ошибка соединения",queued=queued)
        except (ValueError,TypeError) as exc:
            detail=type(exc).__name__
            self._report_failure("invalid_response",detail,
                f"Invalid telemetry response ({detail}); {queued} events queued",
                f"Некорректный ответ телеметрии ({detail}); в очереди {queued} событий",queued=queued)
        except Exception as exc:
            # Do not let a failed license-token refresh kill the telemetry
            # worker; the next normal heartbeat/send will retry the snapshot.
            detail=type(exc).__name__
            self._report_failure("send_failure",detail,
                f"Telemetry send failed ({detail}); snapshot not accepted; {queued} events queued",
                f"Ошибка отправки телеметрии ({detail}); снимок не принят; в очереди {queued} событий",queued=queued)
        finally:
            with self.lock:
                self.in_flight=False
                idle=getattr(self,"_idle",None)
                if idle is not None:idle.notify_all()

    def _discard_queued_events(self):
        events=list(self.store.state.get("telemetry_events",[]))
        ids=sorted({item.get("eventId") for item in events
                    if isinstance(item,dict) and isinstance(item.get("eventId"),str)})
        if ids:self.store.commit("TELEMETRY_ACK",{"eventIds":ids})
        with self.lock:self.ack_pending=[]

    @staticmethod
    def _response_error_code(response):
        try:value=response.json()
        except (ValueError,TypeError,requests.exceptions.JSONDecodeError):return None
        if not isinstance(value,dict):return None
        error=value.get("error") or value.get("code")
        if isinstance(error,dict):error=error.get("code")
        if isinstance(error,str) and __import__('re').fullmatch(r"[A-Za-z0-9_.-]{1,80}",error):
            return error
        return None

    def _set_runtime_status(self, message):
        try:self.guard.set_runtime_status(message,source="telemetry")
        except TypeError:self.guard.set_runtime_status(message)

    def pause_for_reset(self):
        with self.lock:self.reset_pending=True

    def wait_idle(self, timeout=0):
        deadline=time.monotonic()+max(0,float(timeout))
        with self._idle:
            while self.in_flight:
                remaining=deadline-time.monotonic()
                if remaining<=0:return False
                self._idle.wait(remaining)
            return True

    def resume_after_reset(self, generation=None):
        if generation is not None:self.guard.update_history_generation(generation)
        with self.lock:
            self.ack_pending=[]
            self._inventory_cache.clear()
            self.history_reset_pending=False
            self.reset_pending=False

    def mark_manual_history_reset(self):
        with self.lock:self.reset_pending=True
        self._discard_queued_events()
        with self.lock:
            self.history_reset_pending=True
            self.reset_pending=False
        self.store.telemetry_due=True

    def _localized_status(self, english, russian):
        from .i18n import current_locale, localize
        locale=current_locale()
        if english.startswith("NETWORK:"):
            return "NETWORK: "+localize("временная ошибка соединения",locale)
        return russian if locale == "ru" else english
