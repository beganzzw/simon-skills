"""Read-only Desk draft verification. No requests to platform sites."""
import argparse, datetime, hashlib, json, subprocess, sys
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler

class LocalOnly(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError('本地工作台返回重定向，停止核对')

client = build_opener(ProxyHandler({}), LocalOnly())
def get(path, **args):
    with client.open('http://127.0.0.1:8789/api/'+path+'?'+urlencode(args), timeout=30) as f:
        return json.load(f)

def unique(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError('清单含重复字段或重复渠道')
    return obj

def require(ok, message):
    if not ok:
        raise ValueError(message)

def inspect(plan, folder, read=get, only=None):
    root = folder.resolve()
    wid = plan['workId']
    works = [w for w in read('catalog')['works'] if w['id']==wid]
    require(len(works)==1 and works[0]['series']==plan['series'], '作品 ID 缺失或系列不匹配')
    channels = plan['channels']
    require(channels and (only is None or only in channels), '清单没有该渠道')
    cache = {}
    def asset(name, video=False):
        require(isinstance(name,str) and not Path(name).anchor and '..' not in Path(name).parts, '只允许作品内的相对路径')
        p = (root/name).resolve(strict=True)
        require(p.is_relative_to(root) and p.is_file(), f'文件超出作品目录 {name}')
        if p not in cache:
            with p.open('rb') as f:
                cache[p] = {'path':name,'sha256':hashlib.file_digest(f,'sha256').hexdigest()}
        if video and 'durationSeconds' not in cache[p]:
            info = json.loads(subprocess.check_output(['ffprobe','-v','error','-select_streams','v:0','-show_entries','stream=width,height:stream_side_data=rotation:format=duration','-of','json',str(p)]))
            s = info['streams'][0]
            w,h = s['width'],s['height']
            if any(d.get('rotation',0)%180 for d in s.get('side_data_list',[])):
                w,h = h,w
            cache[p].update(width=w,height=h,durationSeconds=float(info['format']['duration']))
        return cache[p]
    result = {}
    for key,c in channels.items():
        if only and only!=key:
            continue
        if c['plan']=='本期不做':
            require(not only, f'{key} 本期不做')
            result[key] = {'plan':c['plan']}
            continue
        require(c['plan']=='发布' and key in works[0]['channels'], f'{key} 计划或目录渠道无效')
        version = plan['versions'][c['version']]
        draft = read('publish',workId=wid,platform=key)
        platform,_,suffix = key.partition('__')
        kind = suffix or 'video'
        require(draft['work']['id']==wid and draft['platform']['id']==platform and draft.get('contentType','video')==kind==version['type'], f'{key} 作品或内容类型不符')
        require(not draft.get('materialError'), f"{key} {draft.get('materialError')}")
        files = {}
        def compare(role,names,exact=True):
            expected = [asset(n,role=='video') for n in names]
            actual = [Path(x['path']).resolve(strict=True) for x in draft['assets'] if x['role']==role]
            paths = [(root/n).resolve() for n in names]
            require((actual==paths if exact else all(p in actual for p in paths)) and len(paths)==len(set(paths)), f'{key} {role} 文件或顺序不符')
            files[role] = expected
        if kind=='video':
            compare('video',[version['file']])
            if version.get('subtitle'):
                files['localSubtitle'] = asset(version['subtitle'])
            require(c['covers'],f'{key} 缺少封面')
            compare('cover',c['covers'],False)
        else:
            names = version.get('images',[])
            require(kind=='article' or names, f'{key} 缺图')
            compare('image',names)
            if kind=='article':
                files['article'] = asset(version['file'])
                require(asset(c['text']['bodyFile'])==files['article'], f'{key} 文章正文文件不符')
        text = dict(c['text'])
        if 'bodyFile' in text:
            name = text.pop('bodyFile')
            asset(name)
            text['body'] = (root/name).read_text('utf-8-sig').strip()
        for field in ('title','body','topics'):
            expected = text[field]
            require(isinstance(expected,str) and (field=='topics' or expected.strip()) and expected.replace('\r\n','\n').strip()==draft['materials'][field].replace('\r\n','\n').strip(),f'{key} {field} 与审定文案不一致')
        result[key] = dict(plan=c['plan'],version=c['version'],files=files,text=text,materialKey=draft['materialKey'],blocked=draft.get('blocked',''),ai=c.get('ai','待核对'))
    return dict(workId=wid,series=plan['series'],stage='备稿核对',checkedAt=datetime.datetime.now().astimezone().isoformat(),channels=result)

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest',type=Path)
    parser.add_argument('--channel')
    parser.add_argument('--save',type=Path)
    parser.add_argument('--against',type=Path)
    args=parser.parse_args()
    try:
        plan=json.loads(args.manifest.read_text('utf-8-sig'),object_pairs_hook=unique)
        result=inspect(plan,args.manifest.parent,only=args.channel)
        if args.against:
            old=json.loads(args.against.read_text('utf-8-sig'),object_pairs_hook=unique)
            require(old['workId']==result['workId'] and old['series']==result['series'], '核对记录来自其他作品')
            if not args.channel:
                require(old['channels'].keys()==result['channels'].keys(), '渠道集合变化')
            for k,entry in result['channels'].items():
                before=old['channels'][k]
                require({x:y for x,y in entry.items() if x!='blocked'}=={x:y for x,y in before.items() if x!='blocked'}, k+' 文件指纹、文案或备稿已变化')
        if args.save:
            with args.save.open('x',encoding='utf8') as f:
                json.dump(result,f,ensure_ascii=False,indent=2)
        for k,r in result['channels'].items():
            print(k,r.get('version',''),r.get('blocked') or ('备稿一致' if 'files' in r else r['plan']))
        if any(c.get('blocked') for c in result['channels'].values()):
            sys.exit(2)
    except (ValueError,TypeError,KeyError,IndexError,AttributeError,OSError,subprocess.SubprocessError) as err:
        sys.exit('核对失败 '+str(err))
