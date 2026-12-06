"""Short Russian explanations for terminal status; no trading decisions."""
import re
from .i18n import localize


def pending_explanation(reason):
    raw=str(reason or '')
    key=raw.split(':',1)[0]
    if key.startswith('event_'):key=key[6:]
    labels={
        'retry_backoff':'пауза перед повтором отклонённого ордера',
        'entry_not_allowed':'сигнал не прошёл повторную проверку входа',
        'market_filter_disabled':'тематика рынка отключена в настройках этого инстанса',
        'market_category_unknown':'тематику рынка не удалось надёжно определить; вход пропущен',
        'merge_pending':'ожидается подтверждение MERGE',
        'basket_pending':'предыдущая корзина ещё сверяется',
        'manual_exit':'рынок закрывается после ручной продажи',
        'account_wait':'баланс и ордера счёта ещё не сверены',
        'no_executable_leg':'ни одна часть корзины пока не готова к отправке',
        'recheck_changed':'объёмы или цена изменились при проверке — пересчёт',
        'outside_horizon':'рынок вне допустимого срока',
        'already_resolved':'рынок уже завершён',
        'target_changed':'трейдер изменил объёмы — пересчитываем действия',
        'source_snapshot_changed':'два снимка трейдера расходятся — нужна сверка',
        'source_group_missing':'позиция отсутствует в данных текущего опроса',
        'buy_required':'нужно докупить',
        'sell_required':'нужно продать',
        'balance':'не хватает свободных денег', 'insufficient_balance':'не хватает свободных денег',
        'balance_below_minimum':'свободных денег меньше $1 для минимальной докупки',
        'cash_reserve':'баланс ниже порога нового рынка',
        'entry_price_distance':'цена ушла за допустимое отклонение',
        'minimum':'объём ниже минимума биржи', 'rounding':'округление до допустимого объёма',
        'rebalance_tolerance':'разница в пределах допуска',
        'source_not_ready':'нет свежего полного снимка трейдера',
        'unavailable':'данные рынка недоступны', 'stale_book':'стакан устарел, нужен свежий',
        'empty_book':'в стакане нет предложений',
        'trader_scale_waiting':'не определён коэффициент копирования',
        'inventory_wait':'сверка фактического остатка токенов',
        'insufficient_ask_depth':'не хватает токенов по допустимой цене',
        'spread':'слишком большой спред', 'crossed_book':'противоречивые цены стакана',
        'budget_limit':'достигнут бюджет события', 'capacity':'не хватает свободных слотов',
        'rebalance_sale':'сначала нужно продать избыток',
        'ratio_mismatch':'пропорции корзины ещё не совпали',
        'copy_quantity_below_minimum':'копируемый объём ниже минимума биржи; нужен минимальный ордер',
        'coverage_lost':'корзина не сохраняет покрытие исходов',
        'coverage_unavailable':'не удалось проверить покрытие исходов',
        'incomplete':'не все части корзины готовы',
        'order':'сверка исполнения ордера', 'awaiting_execution':'ожидание исполнения ордера',
        'busy':'предыдущая операция ещё не завершена', 'started':'ордер отправлен, ожидается результат',
        'external_order':'мешает ордер вне этой стратегии',
        'error':'операция завершилась ошибкой — см. ERROR',
        'deferred':'вход отложен, причина пока не уточнена',
        'source_snapshot_expired':'снимок трейдера устарел',
        'signal_expired':'истекло окно первого входа',
    }
    return localize(labels.get(key,'причина пока не уточнена' if not key else 'ожидание: '+safe_detail(key)))


def safe_detail(text):
    text=re.sub(r'https?://\S+','[адрес скрыт]',str(text))
    text=re.sub(r'(?i)(api[_ -]?(?:key|secret|passphrase)|private[_ -]?key|authorization)\s*[:=]\s*\S+',r'\1=[скрыто]',text)
    text=re.sub(r'\b0x\w+|\b[a-fA-F0-9]{32,}\b','[ID]',text)
    return ' '.join(text.split())[:180]


def error_explanation(error):
    text=str(error);low=text.lower()
    pairs=[
        ('request exception!', 'Временный сетевой сбой CLOB; сверка повторяется автоматически'),
        ('outcome must be reconciled by the caller', 'CLOB не ответил вовремя; бот повторяет сверку перед следующими действиями'),
        ('unable to connect to proxy', 'Нет ответа от прокси до CLOB; бот повторит запрос'),
        ('invalid clob balance response', 'CLOB вернул баланс в неожиданном формате; сверка остановлена до корректного ответа'),
        ('invalid activity response', 'API истории трейдера вернул неожиданный формат; аудит повторится'),
        ('invalid activity row', 'API истории трейдера вернул некорректную запись; аудит повторится'),
        ('deposit merge requires builder', 'Для MERGE не настроены Builder API-ключи в .env'),
        ('deposit relayer http 401', 'Relayer отклонил Builder-ключи: проверь key/secret/passphrase'),
        ('deposit relayer http 403', 'Builder-ключ не имеет доступа к relayer'),
        ('proxy funder does not match', 'Тип 1 не соответствует кошельку; проверь тип подписи'),
        ('deposit funder does not match', 'Deposit wallet не соответствует подписанту'),
        ('signed sell amount', 'Подписанный объём продажи отличается от рассчитанного'),
        ('rounding would distort', 'Округление биржи слишком сильно меняет пропорции'),
        ('insufficient depth', 'Не хватает ликвидности по допустимой цене'),
        ('anchor quantity changed', 'Объём позиции изменился во время проверки'),
        ('source recheck exceeded', 'Проверка трейдера заняла слишком долго; покупка не отправлена'),
        ('submission outcome unknown', 'Ответ на отправку ордера неизвестен; проверяем исполнение'),
        ('acknowledged order missing', 'Биржа не вернула ранее принятый ордер; нужна сверка'),
        ('order hash mismatch', 'ID ордера в ответе биржи не совпал с отправленным'),
        ('order still open', 'Отмена подтверждена, но ордер ещё числится открытым'),
        ('add buy inventory not reconciled', 'Остаток токенов ещё не сверён перед докупкой'),
        ('manual sale inventory not reconciled', 'Остаток после ручной продажи ещё не сверён'),
        ('inventory differs from confirmed fills', 'Остаток биржи отличается от учтённых исполнений'),
        ('token already held outside', 'Токен уже есть на счёте вне этой стратегии'),
        ('local public api request budget busy','Локальный лимитер: запрос ждёт свободной очереди'),
        ('connection refused','Соединение отклонено сервером или прокси'),
        ('timed out','Сервер или прокси не ответил вовремя'),
        ('timeout','Превышено время ожидания ответа'),
        ('502','API вернул 502: шлюз не получил ответ сервера'),
        ('503','API вернул 503: сервис временно недоступен'),
        ('429','API ограничил частоту запросов'),
        ('internal server error','Внутренняя ошибка API биржи'),
        ('database is locked','База занята другим процессом'),
        ('no such table','В базе отсутствует нужная таблица'),
        ('order signature does not match the api key',
         'CLOB не связал API-ключ с подписантом ордера; проверьте привязку MetaMask и Deposit Wallet в Polymarket'),
        ('order signer address has to be the address of the api key',
         'CLOB не связал API-ключ с подписантом ордера; проверьте привязку MetaMask и Deposit Wallet в Polymarket'),
        ('signer address','CLOB не связал API-ключ с подписантом ордера; проверьте привязку MetaMask и Deposit Wallet в Polymarket'),
        ('couldn\'t be fully filled','Недостаточно ликвидности для полного исполнения FOK'),
        ('sell balance not reconciled','Остаток токенов на бирже ещё не сверён для продажи'),
        ('not enough balance','Биржа отклонила ордер: недостаточно баланса или разрешения'),
        ('source scan incomplete','Опрос трейдера не завершён, полного снимка нет'),
        ('source recheck incomplete','Повторная проверка трейдера не завершена'),
    ]
    for needle,label in pairs:
        if needle in low:return localize(label)
    return localize(safe_detail(text) or 'Ошибка без описания; подробности в runtime.log')
