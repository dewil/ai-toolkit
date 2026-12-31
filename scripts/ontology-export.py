#!/usr/bin/env python3
"""Offline Markdown ontology bundle and delivery preview. No transport."""
import argparse
import base64
import hashlib
from html import escape
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import unicodedata

JS_SHA = '9b5293fd4b93ee841010d1089147c585d2a29a7f9605070d2a0d8d3c32f90820'
ROOT = Path(os.environ.get('AI_TOOLKIT_PROJECT_ROOT') or Path(__file__).resolve().parents[1])


class Invalid(Exception):
    pass


def require(ok, message='invalid input'):
    if not ok:
        raise Invalid(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def regular(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1,
            'expected a regular file')
    return path.read_bytes()


def style(*, light):
    from toolkit_mermaid import mermaid_profile
    return json.loads(regular(mermaid_profile(ROOT,light=light)))


class Browser:
    """One clean browser, no network namespace shared with the caller."""
    def __init__(self):
        args = ['/usr/bin/bwrap','--die-with-parent','--unshare-all','--clearenv',
                '--ro-bind','/usr','/usr','--symlink','usr/bin','/bin',
                '--symlink','usr/lib','/lib','--symlink','usr/lib64','/lib64']
        for p in ['/opt/google/chrome','/etc/fonts','/etc/passwd','/etc/group']:
            if Path(p).exists():
                args.extend(['--ro-bind',p,p])
        args.extend(['--tmpfs','/tmp','--dir','/tmp/home','--dev','/dev','--proc','/proc',
                     '--setenv','HOME','/tmp/home','--setenv','PATH','/usr/bin:/bin',
                     '--chdir','/tmp','/bin/sh','-c','exec "$@" 3<&0 4>&1 </dev/null >/dev/null',
                     'renderer','/opt/google/chrome/chrome','--headless=new','--disable-gpu',
                     '--disable-background-networking','--disable-sync','--no-first-run',
                     '--user-data-dir=/tmp/profile','--remote-debugging-pipe'])
        self.p = subprocess.Popen(args,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL,env={'PATH':'/usr/bin:/bin'})
        self.i = 0
        self.buf = bytearray()
        self.sid = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.p.stdin.close()
        if self.p.poll() is None:
            self.p.terminate()
        try:
            self.p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
        self.p.stdout.close()

    def call(self, method, **params):
        self.i += 1
        msg = dict(id=self.i,method=method,params=params)
        if self.sid:
            msg['sessionId'] = self.sid
        signal.alarm(120)
        try:
            self.p.stdin.write(encode(msg)+b'\0')
            self.p.stdin.flush()
            while True:
                while 0 not in self.buf:
                    chunk = self.p.stdout.read1(65536)
                    require(chunk and len(self.buf)<256*1024**2,'isolated Chrome failed or output too large')
                    self.buf.extend(chunk)
                end = self.buf.index(0)
                data = json.loads(self.buf[:end])
                del self.buf[:end+1]
                if data.get('id')==self.i:
                    require('result' in data, 'renderer failed: '+method)
                    return data['result']
        finally:
            signal.alarm(0)

    def js(self, expression):
        r=self.call('Runtime.evaluate',expression=expression,awaitPromise=True,returnByValue=True)
        require('exceptionDetails' not in r,'diagram syntax or browser rendering error')
        return r['result'].get('value')

    def start(self, library, *, light):
        self.light=light
        tab=self.call('Target.createTarget',url='about:blank')['targetId']
        self.sid=self.call('Target.attachToTarget',targetId=tab,flatten=True)['sessionId']
        self.call('Emulation.setDeviceMetricsOverride',width=1550,height=1000,deviceScaleFactor=1,mobile=False)
        self.js("""const csp=document.createElement('meta');csp.httpEquiv='Content-Security-Policy';
          csp.content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src data:";
          document.head.append(csp);true""")
        css='background:#fff;color:#1b1b1b;margin:0' if light else 'background:#1e1e1e;color:white;margin:0'
        self.js('document.body.style.cssText='+json.dumps(css)+';true')
        if library:
            raw=regular(library)
            require(sha(raw)==JS_SHA,'use the verified Mermaid 12.4.1 distribution')
            self.js(raw.decode()+'\n;true')
            cfg=style(light=light)
            cfg.update(startOnLoad=False,securityLevel='strict')
            cfg['flowchart']['useMaxWidth']=False
            self.js('mermaid.initialize('+json.dumps(cfg)+');true')

    def image(self, src, index):
        if self.light:
            from toolkit_mermaid import mermaid_print_source
            src=mermaid_print_source(src)
        dims=self.js("""(async()=>{document.body.replaceChildren();
          const {svg}=await mermaid.render("diagram"+%d,%s);
          document.body.innerHTML=svg;await document.fonts.ready;
          const el=document.body.querySelector('svg');
          if(!el || !el.querySelector('text,foreignObject'))throw Error();
          const {width:w,height:h}=el.viewBox.baseVal;
          el.style.cssText='display:block;margin:12px;max-width:none;width:'+w+'px;height:'+h+'px';
          return [w,h]})()"""%(index,json.dumps(src)))
        w,h=[math.ceil(v)+24 for v in dims]
        require(30<w<=12000 and 30<h<=12000 and w*h<=32000000,'split oversized or empty diagram')
        result=self.call('Page.captureScreenshot',format='png',captureBeyondViewport=True,
                         clip=dict(x=0,y=0,width=w,height=h,scale=min(2,12000/max(w,h))))
        raw=base64.b64decode(result['data'],validate=True)
        require(raw.startswith(b'\x89PNG\r\n\x1a\n') and len(raw)>500,'no PNG')
        return raw, w

    def pdf(self, html):
        self.js("document.documentElement.lang='ru';document.title='Онтология проекта';true")
        self.js('document.body.removeAttribute("style");document.body.innerHTML='+json.dumps(html)+';true')
        self.js('Promise.all([...document.images].map(x=>x.decode()).concat([document.fonts.ready])).then(()=>true)')
        payload=self.call('Page.printToPDF',printBackground=True,preferCSSPageSize=True)
        result=base64.b64decode(payload['data'],validate=True)
        require(result.startswith(b'%PDF-') and b'%%EOF' in result[-1024:],'invalid PDF')
        return result


def parse(path,root):
    raw=regular(path)
    require(len(raw)<=4*1024**2,'oversized source')
    md=raw.decode('utf-8-sig').replace('\r\n','\n')
    if md.startswith('---\n'):
        _,sep,md=md[4:].partition('\n---\n')
        require(sep,'broken frontmatter')
    title=None
    links=[]
    chunks=[]
    block=[]
    fence=None
    def wiki(m):
        dest,_,alias=m[1].partition('|')
        label=alias or dest
        links.append((label,dest))
        return label
    for line in md.splitlines():
        if fence:
            if re.fullmatch(r' {0,3}'+fence[0]+'{'+str(len(fence))+r',}\s*',line):
                if language in ('mermaid','plantuml'):
                    require(block,'empty diagram')
                    chunks.append((language,'\n'.join(block)))
                else:
                    chunks.append(('code','\n'.join([opening,*block,line])))
                block=[]
                fence=None
            else:
                block.append(line)
            continue
        match=re.match(r' {0,3}(`{3,}|~{3,})\s*(\S*)',line)
        if match:
            opening=line
            fence,language=match.groups()
            continue
        if title is None and line.startswith('# '):
            title=line[2:].strip()
            continue
        if re.fullmatch(r'\s*<a\s+(?:name|id)="[^"]*"></a>\s*',line):
            continue
        parts=re.split(r'(`+[^`]*`+)',line)
        for i in range(0,len(parts),2):
            require('![' not in parts[i], 'explicitly resolve embedded files before export')
            parts[i]=re.sub(r'!?\[\[([^\]]+)\]\]',wiki,parts[i])
            parts[i]=re.sub(r'!?\[([^\]]+)\]\(([^)]+)\)',
                            lambda m:m[1]+(' ('+m[2]+')' if m[2].startswith('https://') else ''),parts[i])
        chunks.append(('line',''.join(parts)))
    require(not fence and title and any(b.strip() for _,b in chunks),'empty section, missing H1 or open fence')
    return dict(id=path.relative_to(root).as_posix(),title=title,source_sha256=sha(raw),
                links=links,chunks=chunks,files=[])


def normalize(s):
    return unicodedata.normalize('NFC',s).casefold()


def sources(root):
    paths=[]
    def visit(folder):
        for p in folder.iterdir():
            require(not p.is_symlink(),'symlinks are not allowed')
            if p.name.startswith('.'):
                continue
            if p.is_dir():
                visit(p)
            elif p.suffix.lower()=='.md':
                paths.append(p)
    visit(root)
    require(paths and len(paths)<=500,'empty or oversized source')
    require(sum(p.stat().st_size for p in paths)<=32*1024**2,'oversized source set')

    def natural(p):
        return [int(x) if i%2 else x for i,x in
                enumerate(re.split(r'(\d+)',normalize(p.relative_to(root).as_posix())))]
    paths.sort(key=natural)
    sections=[parse(p,root) for p in paths]
    ids={normalize(s['id']):s['id'] for s in sections}
    require(len(ids)==len(sections),'ambiguous id')
    names={}
    for s in sections:
        for name in (Path(s['id']).stem,Path(s['id']).with_suffix('').as_posix()):
            names.setdefault(normalize(name),set()).add(s['id'])
    for s in sections:
        links=[]
        for label,target in s['links']:
            name=target.split('#')[0].removesuffix('.md')
            found=names.get(normalize(name),set())
            require(len(found)<=1,'ambiguous link')
            if found:
                links.append(dict(label=label,target=next(iter(found))))
        s['links']=links
    return sections


CSS="""<style>@page{size:A3;margin:19mm}
body{font:16px/1.48 Arial,sans-serif;color:#142432}
table{width:100%;border-collapse:collapse;table-layout:fixed;margin:1em 0;font-size:14px}
tr{break-inside:avoid}td,th{padding:7px;border:1px solid #aac1ca;overflow-wrap:anywhere;vertical-align:top}
th{background:#154c60;color:white;text-align:left}tr:nth-child(even){background:#eff6f7}
code{font:14px monospace;background:#eff3f6}h2{border-left:4px solid #228986;padding-left:9px}
article+article{break-before:page}h1,h2,h3{break-after:avoid;color:#135268}
p{margin:0 0 .45em;overflow-wrap:anywhere}pre{white-space:pre-wrap;overflow-wrap:anywhere}
figure{break-inside:avoid;margin:10px auto;text-align:center}
img{max-width:100%;max-height:345mm;height:auto;object-fit:contain}figcaption{font-size:12px;margin-top:8px;color:#425969}
a{color:#145473}nav{margin-bottom:1.5em;border-bottom:1px solid #aac1ca}</style>"""


def inline(line):
    return re.sub(r'\*\*(.+?)\*\*',r'<strong>\1</strong>',
                  re.sub(r'`([^`]+)`',r'<code>\1</code>',escape(line)))


def formatted(rows):
    """Render pipe tables, retaining a plain list for text-only channels."""
    def cells(line):
        return [x.strip().replace(r'\|','|') for x in
                re.split(r'(?<!\\)\|',line.strip().strip('|'))]
    i=0
    while i<len(rows):
        kind,line=rows[i]
        if (kind=='line' and line.strip().startswith('|') and i+1<len(rows)
                and rows[i+1][0]=='line' and rows[i+1][1].strip().startswith('|')
                and all(re.fullmatch(r':?-{2,}:?',x) for x in cells(rows[i+1][1]))):
            keys=cells(line)
            table=['<table><thead><tr>'+''.join('<th>'+inline(k)+'</th>' for k in keys)
                   +'</tr></thead><tbody>']
            plain=[]
            i+=2
            while i<len(rows) and rows[i][0]=='line' and rows[i][1].strip().startswith('|'):
                values=cells(rows[i][1])
                require(len(values)==len(keys),'inconsistent table width')
                table.append('<tr>'+''.join('<td>'+inline(v)+'</td>' for v in values)+'</tr>')
                plain.append('- '+' · '.join(k+' — '+v for k,v in zip(keys,values)))
                i+=1
            require(plain,'empty table')
            yield 'table',('\n'.join(plain),''.join(table)+'</tbody></table>')
        else:
            yield kind,line
            i+=1


def render(bundle,sections,target,lib):
    require(not any(k=='plantuml' for s in sections for k,_ in s['chunks']),
            'PlantUML needs an approved local renderer')
    need=any(k=='mermaid' for s in sections for k,_ in s['chunks'])
    require(not need or lib,'provide --mermaid-js for diagrams')
    if need and target=='pdf':
        from toolkit_mermaid import MERMAID_MAX_UPSCALE
    if lib:
        require(lib.resolve()==lib.absolute() and lib.stat().st_size<=10000000)
    def artifact(name,body):
        with (bundle/name).open('xb') as f:
            f.write(body)
        return dict(name=name,sha256=sha(body))
    from contextlib import nullcontext
    with Browser() if need or target=='pdf' else nullcontext() as browser:
        if browser:
            browser.start(lib if need else None,light=target in ('pdf','asana'))
        html=[CSS]
        if len(sections)==1 and sum(kind=='mermaid' for kind,_ in sections[0]['chunks'])<=1:
            html.append('<style>@page{size:A4;margin:16mm}img{max-height:210mm}</style>')
        if len(sections)>1:
            html.append('<nav><h1>Онтология</h1>')
            for s in sections:
                html.append('<p><a href="#s'+sha(s['id'].encode())+'">'+escape(s['title'])+'</a></p>')
            html.append('</nav>')
        counter=0
        for s in sections:
            prefix=sha(s['id'].encode())
            html.append('<article id="s'+prefix+'"><h1>'+escape(s['title'])+'</h1>')
            text=[]
            n=0
            for kind,line in formatted(s.pop('chunks')):
                if kind=='table':
                    text.append(line[0])
                    html.append(line[1])
                    continue
                if kind=='mermaid':
                    n+=1
                    counter+=1
                    try:
                        png, width=browser.image(line,counter)
                    except Invalid as err:
                        raise Invalid(f'diagram {counter}: {err}') from err
                    name=f'{prefix[:12]}-diagram-{n:03}.png'
                    s['files'].append(artifact(name,png))
                    alt=f"{s['title']} — схема {n}"
                    text.append(alt+' ('+name+')')
                    if target=='pdf':
                        html.append(f'<figure><img style="width: {width * MERMAID_MAX_UPSCALE}px" alt="'+
                                    escape(alt)+'" src="data:image/png;base64,'+
                                    base64.b64encode(png).decode()+'"><figcaption>'+escape(alt)+' · '+name+'</figcaption></figure>')
                else:
                    text.append(line)
                    if kind=='code':
                        html.append('<pre>'+escape(line)+'</pre>')
                    elif line.startswith('##'):
                        html.append('<h2>'+inline(line.lstrip('# '))+'</h2>')
                    elif line.strip():
                        html.append('<p>'+inline(line)+'</p>')
            html.append('</article>')
            s['text']='\n'.join(text).strip()
            s['files'].append(artifact(prefix[:12]+'.txt',s['text'].encode()))
        if target=='pdf':
            return artifact('ontology.pdf',browser.pdf(''.join(html)))
    return None


def build(args):
    src=args.source.absolute()
    out=args.out.absolute()
    require(src.resolve()==src and src.is_dir(),'bad source path')
    require(out.parent.resolve(strict=True)==out.parent and not out.is_relative_to(src)
            and not os.path.lexists(out),'use a new directory outside the source')
    for folder in out.parents:
        require(not any(os.path.lexists(folder/n) for n in ('.obsidian','.stfolder','.AI','.git')),
                'output must be outside vault and repository')
    sections=sources(src)
    if args.section:
        sections=[s for s in sections if s['id']==args.section]
        require(len(sections)==1,'unknown section')
        sections[0]['links']=[]
    with tempfile.TemporaryDirectory(dir=out.parent) as temp:
        stage=Path(temp)/'result'
        stage.mkdir(mode=0o700)
        pdf=render(stage,sections,args.target,args.mermaid_js)
        data=dict(schema_version=1,sections=sections,target=args.target)
        if pdf:
            data['pdf']=pdf
        raw=encode(data)
        (stage/'manifest.json').write_bytes(raw)
        (stage/'manifest.sha256').write_text(sha(raw)+'\n')
        for s in sections:
            srcfile=src/s['id']
            require(srcfile.resolve()==srcfile and sha(regular(srcfile))==s['source_sha256'],'source changed')
        require(not os.path.lexists(out),'destination changed')
        stage.rename(out)
    return dict(ok=True,digest=sha(raw),sections=len(sections),
                diagrams=sum(len(s['files'])-1 for s in sections))


def verify(folder):
    require(folder.resolve()==folder.absolute(),'bad bundle')
    raw=regular(folder/'manifest.json')
    require(regular(folder/'manifest.sha256')==(sha(raw)+'\n').encode(),'manifest changed')
    obj=json.loads(raw)
    require(obj['schema_version']==1 and obj['sections'] and encode(obj)==raw)
    names={'manifest.json','manifest.sha256'}
    artifacts=[f for s in obj['sections'] for f in s['files']]
    if 'pdf' in obj:
        artifacts.append(obj['pdf'])
    for f in artifacts:
        name=f['name']
        require(re.fullmatch(r'(?:[a-f0-9]{12}(?:\.txt|-diagram-\d+\.png)|ontology\.pdf)',name)
                and name not in names and sha(regular(folder/name))==f['sha256'],'artifact changed')
        names.add(name)
    require(names==set(os.listdir(folder)),'unexpected bundle contents')
    return obj


def plan(data,target):
    out=dict(ok=True,digest=sha(encode(data)),target=target,transport='offline',sections=len(data['sections']))
    if target=='telegram':
        if 'pdf' in data:
            out['messages']=[dict(text='Онтология проекта. Разделов: '+str(len(data['sections'])),
                                  file=data['pdf']['name'])]
            out['preview_digest']=sha(encode(out))
            return out
        messages=[]
        for s in data['sections']:
            body=s['title']+'\n\n'+s['text']
            while body:
                # A non-BMP code point takes two UTF-16 code units.
                limit=min(len(body),4096)
                while len(body[:limit].encode('utf-16-le'))>8192:
                    limit-=1
                end=limit if limit==len(body) else body.rfind('\n',0,limit)+1 or limit
                messages.append(dict(text=body[:end]))
                body=body[end:]
            messages.extend(dict(file=f['name']) for f in s['files'] if f['name'].endswith('.png'))
        out['messages']=messages
    elif target=='pdf':
        require('pdf' in data,'build with --target pdf')
        out['pdf']=data['pdf']
    else:
        out['tasks'] = [
            dict(id=s['id'], title=s['title'], text=s['text'], links=s['links'],
                 files=[f for f in s['files'] if f['name'].endswith('.png')])
            for s in data['sections']
        ]
    out['preview_digest']=sha(encode(out))
    return out


def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=['build','plan','check'])
    parser.add_argument('--target',choices=['asana','pdf','telegram'],default='asana')
    for name in ('source','out','mermaid-js','bundle'):
        parser.add_argument('--'+name,type=Path)
    parser.add_argument('--section')
    parser.add_argument('--expect',help='expected SHA-256 of manifest.json')
    args=parser.parse_args()
    def timeout(*_):
        raise Invalid('renderer timed out')
    signal.signal(signal.SIGALRM,timeout)
    try:
        if args.command=='build':
            require(args.source and args.out and not args.bundle and not args.expect,'need --source and --out')
            result=build(args)
        else:
            require(args.bundle and not (args.source or args.out or args.section or args.mermaid_js),
                    'use --bundle')
            data=verify(args.bundle)
            digest=sha(encode(data))
            require(args.expect is None or args.expect==digest,'unexpected manifest digest')
            result=plan(data,args.target) if args.command=='plan' else dict(ok=True,digest=digest,sections=len(data['sections']))
        print(encode(result).decode())
        return 0
    except Invalid as err:
        print(str(err),file=sys.stderr)
    except (OSError,ValueError,TypeError,KeyError,IndexError,AttributeError,RuntimeError,ArithmeticError):
        print('export failed; check bundle, permissions and offline renderer',file=sys.stderr)
    return 2


if __name__=='__main__':
    sys.exit(main())
