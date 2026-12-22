"""One reviewed attachment on an existing, single-project Asana task."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import time
import urllib.parse
import urllib.request


LIMIT = 64 * 1024**2
API = "https://app.asana.com/api/1.0"


def require(condition):
    if not condition:
        raise ValueError("Attachment precondition failed")


def gid(value):
    require(isinstance(value, str) and re.fullmatch('[1-9][0-9]{0,30}', value))
    return value


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()


def read_file(path):
    path = Path(path).absolute()
    require(path.resolve() == path and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,154}\.(pdf|png)', path.name))
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as f:
        info = os.fstat(f.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size <= LIMIT)
        data = f.read(LIMIT+1)
        require(len(data) == info.st_size)
    if path.suffix == '.pdf':
        require(data.startswith(b'%PDF-') and data.rstrip().endswith(b'%%EOF'))
    else:
        require(data.startswith(b'\x89PNG\r\n\x1a\n') and data.endswith(b'IEND\xaeB`\x82'))
    return data


def save(path, obj):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(encode(obj))
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def run(api, workspace, project, task, path, state, approval=None):
    workspace, project, task = map(gid, (workspace, project, task))
    path = Path(path)
    data = read_file(path)
    state = Path(state).absolute()
    require(state.resolve() == state)
    require(not any((p / marker).exists() for p in (state, *state.parents)
                    for marker in ('.git', '.AI', '.obsidian', '.stfolder')))
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(state.stat().st_uid == os.getuid() and stat.S_IMODE(state.stat().st_mode) == 0o700)
    journal = state / (task + '.json')
    fd = os.open(state / (task + '.lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        prev = None
        if os.path.lexists(journal):
            info = journal.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600)
            prev = json.loads(journal.read_bytes())
            require(prev['status'] in {'preview', 'uncertain', 'verified'})
        account = gid(api.scope(workspace, project, task))
        scope = dict(account=account, workspace=workspace, project=project, task=task,
                     file=path.name, size=len(data), sha256=sha(data))
        def snapshot():
            rows = api.files(task)
            require(len(rows) < 100 and len({gid(r['gid']) for r in rows}) == len(rows))
            return sorted(rows, key=lambda x:x['gid'])

        rows = snapshot()
        matches = [r for r in rows if r['name']==path.name and r['sha256']==scope['sha256']]
        if prev and prev['status']=='uncertain':
            require(prev['scope']==scope and len(matches)==1)
            require([r for r in rows if r not in matches]==prev['before'])
            prev.update(status='verified', attachment=matches[0]['gid'])
            save(journal, prev)
            return dict(scope, status='verified', attachment=matches[0]['gid'], digest=prev['digest'])
        if approval is None:
            now = int(time.time())
            if not (prev and prev['status']=='preview' and prev['scope']==scope
                    and prev['before']==rows and prev['issued']<=now<prev['expires']):
                prev = dict(scope=scope, before=rows, issued=now, expires=now+1800,
                            nonce=secrets.token_hex(16))
                prev.update(status='preview', digest=sha(encode(prev)))
                save(journal, prev)
            return dict(scope, digest=prev['digest'], expires=prev['expires'],
                        status='unchanged' if matches else 'preview', existing=len(rows))
        require(prev and prev['scope']==scope and prev['digest']==approval)
        require(prev['status']=='preview' and prev['before']==rows)
        require(sha(encode({k:v for k,v in prev.items() if k not in ('status','digest')}))==approval)
        require(prev['issued']<=time.time()<prev['expires'])
        if matches:
            return dict(scope, status='unchanged', attachment=matches[0]['gid'])
        require(len(rows)<99 and api.scope(workspace,project,task)==account)
        prev['status']='uncertain'
        save(journal,prev)
        try:
            require(prev['issued']<=time.time()<prev['expires'])
            attached=gid(api.upload(task,path.name,data))
            final=snapshot()
            require(final==sorted(rows+[dict(gid=attached,name=path.name,sha256=scope['sha256'])],
                                  key=lambda x:x['gid']))
            require(api.scope(workspace,project,task)==account)
        except Exception:
            raise ValueError('Upload outcome uncertain; reconcile with preview only') from None
        prev.update(status='verified',attachment=attached)
        save(journal,prev)
        return dict(scope,status='verified',attachment=attached)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args):
        return None


class Asana:
    def __init__(self, token, context):
        self.token=token
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect,
                                               urllib.request.HTTPSHandler(context=context))

    def request(self, route, body=None, mime=None):
        headers={'Authorization':'Bearer '+self.token, 'Accept':'application/json'}
        if mime:
            headers['Content-Type']=mime
        req=urllib.request.Request(API+route, data=body, headers=headers)
        with self.opener.open(req,timeout=60) as response:
            result=json.loads(response.read(4*1024**2))
        require(not result.get('next_page'))
        return result['data']

    def scope(self, workspace, project, task):
        user=self.request('/users/me?opt_fields=gid')
        board=self.request('/projects/'+gid(project)+'?opt_fields=workspace.gid')
        item=self.request('/tasks/'+gid(task)+'?opt_fields=workspace.gid,projects.gid')
        require(board['gid']==project and item['gid']==task)
        require(board['workspace']['gid']==item['workspace']['gid']==workspace)
        require([p['gid'] for p in item['projects']]==[project])
        return gid(user['gid'])

    def files(self, task):
        result=[]
        items=self.request('/attachments?parent='+gid(task)+'&limit=100&opt_fields=gid,name')
        require(isinstance(items,list) and len(items)<100)
        total=0
        for item in items:
            key=gid(item['gid'])
            detail=self.request('/attachments/'+key+'?opt_fields=name,download_url,parent.gid,host')
            require(detail['gid']==key and detail['parent']['gid']==task and detail['host']=='asana')
            require(item['name']==detail['name'])
            url=detail['download_url']
            parts=urllib.parse.urlsplit(url)
            require(parts.scheme=='https' and parts.netloc==parts.hostname and
                    re.fullmatch(r'(?:(?:[a-z0-9-]+\.)*asanausercontent\.com|(?:asana[a-z0-9.-]*\.)?s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com)',parts.netloc))
            with self.opener.open(urllib.request.Request(url),timeout=60) as stream:
                raw=stream.read(LIMIT+1)
            total+=len(raw)
            require(len(raw)<=LIMIT and total<=128*1024**2)
            result.append(dict(gid=key,name=item['name'],sha256=sha(raw)))
        return result

    def upload(self,task,name,data):
        boundary=secrets.token_hex(24)
        mime='application/pdf' if name.endswith('.pdf') else 'image/png'
        body=(f'--{boundary}\r\nContent-Disposition: form-data; name="parent"\r\n\r\n{gid(task)}\r\n'
              f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
              f'Content-Type: {mime}\r\n\r\n').encode()+data+f'\r\n--{boundary}--\r\n'.encode()
        return self.request('/attachments',body,'multipart/form-data; boundary='+boundary)['gid']

