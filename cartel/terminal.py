"""Update dashboard rows without repeatedly destroying unchanged OSC 8 links."""
class Dashboard:
    def __init__(self):
        self.lines=[]
        self.size=None
        self.active=False

    def frame(self,text,width,height):
        height=max(1,height)
        lines=text.split('\n')[:height]
        close='\033]8;;\033\\\033[0m'
        reset=self.size!=(width,height)
        output=[]
        if not self.active:
            output.append(close+'\033[?1049h\033[?25l')
            self.active=True
        if reset:output.append(close+'\033[2J')
        previous=[] if reset else self.lines
        for i in range(max(len(lines),len(previous))):
            new=lines[i] if i<len(lines) else ''
            old=previous[i] if i<len(previous) else None
            if new!=old:
                output.append(close+f'\033[{i+1};1H\033[2K'+new+close)
        self.lines=lines;self.size=(width,height)
        if output:output.append(f'\033[{min(height,len(lines)+1)};1H')
        return ''.join(output)

    def close(self):
        """Restore the shell screen/cursor even after an interrupted refresh."""
        if not self.active:return ''
        self.active=False;self.lines=[];self.size=None
        return '\033]8;;\033\\\033[0m\033[?25h\033[?1049l'
