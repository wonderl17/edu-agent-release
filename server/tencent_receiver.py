#!/usr/bin/python3
"""Restricted stdin deployment receiver for the Tencent Production host."""
import base64
import contextlib
import datetime as dt
import fcntl
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from urllib.parse import urlsplit

os.umask(0o077)
ROOT=Path('/opt/teaching-ai-production');OPS=ROOT/'operations/release'
RELEASES=ROOT/'releases';OVERRIDE=OPS/'compose.release.yaml';STATE=OPS/'state'
PROJECT='teaching-production'
PROTOCOL='teaching-production-ci-v1';SOURCE='shukezhinao/edu-agent'
MAX_BUNDLE=8*1024**3;MAX_DIAGNOSTICS=5*1024**2;MAX_IMAGES=32*1024**3;MAX_WEB=512*1024**2
MAX_RELAY=5*1024**3
DOCKER=['/usr/bin/docker','--host','unix:///var/run/docker.sock']
EXAM_BINDING=Path('/etc/past-exam-bot/dot-preflight.json')
EXAM_WORKER_LOCK=Path('/var/lib/past-exam-bot/dot-preflight.lock')
EXAM_GATEWAY_MOUNT='/run/shukezhinao-preflight-web'
EXAM_GATEWAY_SOURCE='/var/lib/shukezhinao-preflight-web/socket'
EXAM_IMPORTER='/app/apps/api/dist/past-exam-transfer.mjs'
EXAM_IMAGE_REF=r'docker\.cnb\.cool/shukezhinao/edu-agent-cloud-build/api@sha256:[0-9a-f]{64}'
EXAM_PINS={'api_image','api_image_id','api_revision','importer_sha256'}
phase='protocol';run_dir=None;ops=None
timing_rows=[];timing_started=None;phase_started=None;maintenance_started=None
client_done=threading.Event();client_cancelled=threading.Event();client_reason=None;monitor_thread=None;rolling_back=False

class Refused(Exception):pass
def require(ok,code):
 if not ok:raise Refused(code)
def utc():return dt.datetime.now(dt.timezone.utc).isoformat().replace('+00:00','Z')
def private(path,modes=(0o600,)):
 p=Path(path);s=p.lstat();require(stat.S_ISREG(s.st_mode)and not p.is_symlink()and p.resolve()==p and s.st_uid==0 and s.st_gid==0 and stat.S_IMODE(s.st_mode)in modes,'UNSAFE_PRIVATE_FILE')
def unique_json(pairs):
 result={}
 for k,v in pairs:require(k not in result,'DUPLICATE_JSON_KEY');result[k]=v
 return result
def decode(data):
 try:return json.loads(data,object_pairs_hook=unique_json)
 except Refused:raise
 except Exception:raise Refused('INVALID_JSON')
def atomic(path,value):
 path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
 require(path.parent.resolve()==path.parent and path.parent.stat().st_uid==0,'UNSAFE_STATE_PATH')
 if path.exists()or path.is_symlink():private(path)
 temp=path.with_name(path.name+'.tmp-'+uuid.uuid4().hex)
 fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
 with os.fdopen(fd,'wb')as f:f.write(value if isinstance(value,bytes)else(json.dumps(value,sort_keys=True,separators=(',',':'))+'\n').encode());f.flush();os.fsync(f.fileno())
 os.replace(temp,path)
def sibling_module(name):
 require(name in('release_capacity','maintenance_gate'),'HELPER_MODULE_REFUSED')
 path=OPS/(name+'.py');private(path)
 spec=importlib.util.spec_from_file_location('production_'+name,path);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
 return module
def timing_start():
 global timing_rows,timing_started,phase_started,maintenance_started
 timing_rows=[];timing_started=phase_started=time.perf_counter();maintenance_started=None
def release_phase(name):
 global phase,phase_started
 now=time.perf_counter()
 if timing_started is not None and phase_started is not None:
  timing_rows.append({'name':phase,'durationMs':min(10800000,max(0,round((now-phase_started)*1000)))})
 phase=name;phase_started=now
def timing_summary():
 if timing_started is None:return None
 now=time.perf_counter();rows=list(timing_rows)
 if phase_started is not None:rows.append({'name':phase,'durationMs':min(10800000,max(0,round((now-phase_started)*1000)))})
 allowed={'release-preflight','registry-pull','receive','relay-download','validate-artifacts','load-images','candidate-preflight',
  'api-shutdown-acceptance','drain','worker-drain','worker-stop','migration','activate','verify','rollback','stage-registry-pull',
  'stage-relay-download','stage-validate','stage-load-images','gate-quiesce','gate-await','gate-critical','gate-release'}
 return{'schemaVersion':1,'phases':[row for row in rows if row['name']in allowed][:64],
  'totalDurationMs':min(10800000,max(0,round((now-timing_started)*1000))),
  'maintenanceDurationMs':min(10800000,max(0,round((now-maintenance_started)*1000)))if maintenance_started is not None else 0}
def attach_timings(result):
 value=timing_summary()
 if value is not None:
  result['timingSummary']=value
  # Observability must not replace the release or cancellation result.
  try:
   if run_dir:atomic(run_dir/'release-timings.json',value)
  except Exception:pass
 return result
def header(stream):
 raw=stream.readline(16385);require(len(raw)<=16384 and raw.endswith(b'\n'),'HEADER_LIMIT_OR_TERMINATOR')
 h=decode(raw);require(isinstance(h,dict),'HEADER_OBJECT_REQUIRED')
 action=h.get('action');require(action in('verify','capacity','build-preflight','release-status','record-attempt','deploy','stage','diagnostics','prepare-transfer','prepare-registry','resume-transfer'),'ACTION_REFUSED')
 expected={'protocol','action','sourceRepository','sourceSha','version'}
 if action=='build-preflight':expected.add('backend')
 if action in('deploy','stage','diagnostics','prepare-transfer','prepare-registry'):expected|={'bundleBytes','bundleSha256'}
 if action in('deploy','stage'):expected.add('clientKeepsInputOpen')
 if action in('deploy','stage')and'transferTicket'in h:expected.add('transferTicket')
 if action=='resume-transfer':expected.add('previousTransferTicket')
 if action=='release-status':
  if'previousTransferTicket'in h:expected.add('previousTransferTicket')
  else:expected|={'bundleBytes','bundleSha256'}
 if action=='prepare-registry':expected.add('registryManifest')
 if action in('deploy','resume-transfer')and'initialGateId'in h:expected.add('initialGateId')
 if action in('deploy','stage','record-attempt','prepare-transfer','prepare-registry','resume-transfer')and('allowSameVersionSourceChange'in h or'expectedCurrentSourceSha'in h):expected|={'allowSameVersionSourceChange','expectedCurrentSourceSha'}
 if action=='diagnostics'and'runId'in h:expected.add('runId')
 require(set(h)==expected and h.get('protocol')==PROTOCOL,'PROTOCOL_OR_FIELDS_REFUSED')
 if action=='build-preflight':require(h.get('backend')in('cnb','cos'),'BUILD_BACKEND_REFUSED')
 if action in('deploy','stage'):require(h.get('clientKeepsInputOpen')is True,'CLIENT_LIVENESS_REQUIRED')
 if'transferTicket'in h:require(isinstance(h['transferTicket'],str)and re.fullmatch('[0-9a-f]{32}',h['transferTicket']),'TRANSFER_TICKET_REFUSED')
 if'previousTransferTicket'in h:require(isinstance(h['previousTransferTicket'],str)and re.fullmatch('[0-9a-f]{32}',h['previousTransferTicket']),'TRANSFER_TICKET_REFUSED')
 if'initialGateId'in h:require(isinstance(h['initialGateId'],str)and re.fullmatch('[0-9a-f]{32}',h['initialGateId']),'INITIAL_GATE_ID_REFUSED')
 if'allowSameVersionSourceChange'in h:require(h['allowSameVersionSourceChange']is True and isinstance(h['expectedCurrentSourceSha'],str)and re.fullmatch('[0-9a-f]{40}',h['expectedCurrentSourceSha']),'SAME_VERSION_OVERRIDE_REFUSED')
 require(h.get('sourceRepository')==SOURCE,'SOURCE_REPOSITORY_REFUSED')
 require(isinstance(h.get('sourceSha'),str)and re.fullmatch('[0-9a-f]{40}',h['sourceSha']),'SOURCE_SHA_REFUSED')
 require(isinstance(h.get('version'),str)and len(h['version'])<=80 and re.fullmatch(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?',h['version']),'VERSION_REFUSED')
 version_main,_,build=h['version'].partition('+');_,has_pre,pre=version_main.partition('-')
 if has_pre:require(all(x and(not x.isdigit()or x=='0'or not x.startswith('0'))for x in pre.split('.')),'SEMVER_PRERELEASE_REFUSED')
 if'+'in h['version']:require(all(build.split('.')),'SEMVER_BUILD_REFUSED')
 if action in('deploy','stage','diagnostics','prepare-transfer','prepare-registry')or action=='release-status'and'previousTransferTicket'not in h:
  limit=MAX_BUNDLE if action in('deploy','stage','release-status')else MAX_RELAY if action in('prepare-transfer','prepare-registry')else MAX_DIAGNOSTICS
  require(type(h['bundleBytes'])is int and 0<h['bundleBytes']<=limit,'PAYLOAD_SIZE_REFUSED')
  require(isinstance(h['bundleSha256'],str)and re.fullmatch('[0-9a-f]{64}',h['bundleSha256']),'PAYLOAD_HASH_REFUSED')
 if'runId'in h:require(isinstance(h['runId'],str)and re.fullmatch('[0-9]{1,24}',h['runId']),'RUN_ID_REFUSED')
 return h
def hash_file(path):
 h=hashlib.sha256()
 with open(path,'rb')as f:
  for b in iter(lambda:f.read(1024*1024),b''):h.update(b)
 return h.hexdigest()
def receive(stream,path,size,digest,require_eof=True):
 h=hashlib.sha256();remaining=size
 with path.open('xb')as f:
  while remaining:
   b=stream.read(min(1024*1024,remaining));require(bool(b),'PAYLOAD_TRUNCATED');f.write(b);h.update(b);remaining-=len(b)
  f.flush();os.fsync(f.fileno())
 if require_eof:require(stream.read(1)==b'','PAYLOAD_TRAILING_BYTES')
 require(h.hexdigest()==digest,'PAYLOAD_HASH_MISMATCH')
def client_monitor(stream):
 global client_reason
 while not client_done.is_set():
  try:
   ready,_,_=select.select([stream.fileno()],[],[],0.2)
   if not ready:continue
   data=os.read(stream.fileno(),1)
  except Exception:data=b''
  if client_done.is_set():return
  client_reason='CLIENT_TRAILING_BYTES'if data else'CLIENT_DISCONNECTED'
  client_cancelled.set();os.kill(os.getpid(),signal.SIGUSR1);return
def start_liveness(stream):
 global monitor_thread
 monitor_thread=threading.Thread(target=client_monitor,args=(stream,),daemon=True);monitor_thread.start()
def finish_liveness():
 client_done.set()
 if monitor_thread and monitor_thread is not threading.current_thread():monitor_thread.join(timeout=1)
def regular_member(m):
 require(m.isfile()and m.type in(tarfile.REGTYPE,tarfile.AREGTYPE)and not m.pax_headers,'ARCHIVE_MEMBER_TYPE_REFUSED')
def safe_name(name):
 p=PurePosixPath(name)
 require(bool(name)and'\x00'not in name and not name.startswith(('/', './'))and all(x not in('..','.')for x in name.split('/'))and str(p)==name.rstrip('/'),'ARCHIVE_PATH_REFUSED')
 return p
def unpack_bundle(path,destination):
 allowed={'manifest.json','images.tar.zst','web.tar.gz'};found=set()
 with path.open('rb')as archive:
  for m in tar_members(archive):
   regular_member(m);require(m.name in allowed and m.name not in found,'BUNDLE_MEMBER_REFUSED');found.add(m.name)
   require(0<m.size<=(1024**2 if m.name=='manifest.json'else MAX_BUNDLE),'BUNDLE_MEMBER_SIZE_REFUSED')
   with(destination/m.name).open('xb')as out:copy_exact(archive,out,m.size)
 require(found==allowed,'BUNDLE_FILES_MISSING')
def copy_exact(source,destination,size):
 remaining=size
 while remaining:
  block=source.read(min(1024*1024,remaining));require(bool(block),'ARCHIVE_TRUNCATED');destination.write(block);remaining-=len(block)
def tar_members(stream):
 # Parse physical headers ourselves: reject GNU/PAX extensions before tarfile
 # can allocate an attacker-sized extended metadata header.
 while True:
  block=stream.read(512);require(len(block)==512,'ARCHIVE_TRUNCATED')
  if not any(block):
   tail=stream.read(10241);require(len(tail)<=10240 and not any(tail),'ARCHIVE_TRAILING_CONTENT');return
  try:member=tarfile.TarInfo.frombuf(block,'utf-8','strict')
  except Exception:raise Refused('ARCHIVE_HEADER_INVALID')
  require(member.type in(tarfile.REGTYPE,tarfile.AREGTYPE,tarfile.DIRTYPE),'ARCHIVE_MEMBER_TYPE_REFUSED')
  require(member.size>=0,'ARCHIVE_MEMBER_SIZE_REFUSED')
  require(not member.isdir()or member.size==0,'ARCHIVE_DIRECTORY_SIZE_REFUSED')
  yield member
  padding=(-member.size)%512
  if padding:require(stream.read(padding)==b'\0'*padding,'ARCHIVE_PADDING_INVALID')
def manifest(path,h):
 m=decode(path.read_bytes());require(isinstance(m,dict)and set(m)=={'schemaVersion','deployment','sourceRepository','sourceSha','version','images','files'},'MANIFEST_FIELDS_REFUSED')
 require(type(m['schemaVersion'])is int and m['schemaVersion']==1 and m['deployment']=='teaching-production'and all(m[k]==h[k]for k in('sourceRepository','sourceSha','version')),'MANIFEST_IDENTITY_MISMATCH')
 require(set(m['images'])=={'api','worker'}and set(m['files'])=={'images.tar.zst','web.tar.gz'},'MANIFEST_ARTIFACT_SET_REFUSED')
 for kind,item in m['images'].items():
  require(isinstance(item,dict)and set(item)=={'tag','id'}and item['tag']=='teaching-ai-production/'+kind+':'+h['sourceSha']and isinstance(item['id'],str)and re.fullmatch('sha256:[0-9a-f]{64}',item['id']),'MANIFEST_IMAGE_REFUSED')
 for name,item in m['files'].items():
  require(isinstance(item,dict)and set(item)=={'bytes','sha256'}and type(item['bytes'])is int and item['bytes']>0 and isinstance(item['sha256'],str)and re.fullmatch('[0-9a-f]{64}',item['sha256']),'MANIFEST_FILE_METADATA_REFUSED')
  f=path.parent/name;require(f.stat().st_size==item['bytes']and hash_file(f)==item['sha256'],'MANIFEST_FILE_HASH_MISMATCH')
 return m
def desktop_ui_candidate(web,h,*,incoming=False):
 # No code from the artifact executes on the host. A release without this
 # directory is a pre-updater image and must remain recoverable.
 directory=web/'desktop-ui'
 if not directory.exists():return None
 request=directory/'request.json'
 require(request.is_file()and request.stat().st_size<=8192,'UI_REQUEST_MISSING')
 raw=request.read_bytes();m=decode(raw)
 require(isinstance(m,dict)and m.get('format')=='skzn-desktop-ui-v1'and
         m.get('version')==h['version']and m.get('buildSha')==h['sourceSha']and
         all(isinstance(m.get(k),str)and re.fullmatch('[a-f0-9]{64}',m[k])for k in('sha256','indexHash','storage'))and
         type(m.get('bytes'))is int and 0<m['bytes']<=192*1024**2 and
         type(m.get('indexBytes'))is int and 0<m['indexBytes']<=min(m['bytes'],2*1024**2),
         'UI_SOURCE_MISMATCH')
 pack=directory/(m['sha256']+'.pack')
 allowed={request,pack}
 if not incoming:allowed.add(directory/'manifest.json')
 require(set(directory.iterdir())<=allowed and pack.is_file()and pack.stat().st_size==m['bytes']and
         hash_file(pack)==m['sha256'],'UI_BUNDLE_MISMATCH')
 with pack.open('rb')as f:
  require(hashlib.sha256(f.read(m['indexBytes'])).hexdigest()==m['indexHash'],'UI_INDEX_MISMATCH')
 require(desktop_ui_signer()==m.get('publicKey'),'UI_SIGNER_MISMATCH')
 return raw

def desktop_ui_signer():
 key=OPS/'desktop-ui-ed25519.pem'
 require(key.is_file(),'UI_SIGNER_MISSING');private(key)
 public=command(['/usr/bin/openssl','pkey','-in',str(key),'-pubout','-outform','DER'],timeout=10)
 require(len(public)==44 and public.startswith(bytes.fromhex('302a300506032b6570032100')),'UI_SIGNER_MISMATCH')
 return base64.b64encode(public).decode()

def publish_desktop_ui(web,expected):
 # Stage never issues signatures. Only a healthy activated Web tree receives
 # the signed pointer, as the final step inside the existing rollback boundary.
 if expected is None:return
 directory=web/'desktop-ui';request=directory/'request.json';target=directory/'manifest.json'
 require(request.read_bytes()==expected,'UI_REQUEST_CHANGED')
 key=OPS/'desktop-ui-ed25519.pem';private(key)
 signature=command(['/usr/bin/openssl','pkeyutl','-sign','-rawin','-inkey',str(key),'-in',str(request)],timeout=10)
 require(len(signature)==64,'UI_SIGNATURE_INVALID')
 envelope=dict(payload=base64.b64encode(expected).decode(),signature=base64.b64encode(signature).decode())
 data=json.dumps(envelope,separators=(',',':')).encode()
 if target.exists():require(target.read_bytes()==data,'UI_SIGNATURE_COLLISION')
 else:
  atomic(target,data);target.chmod(0o644);sync_directory(directory)
 served=command(['/usr/bin/curl','--silent','--show-error','--fail','--max-time','10','--max-filesize','16384',
                 'http://127.0.0.1:28080/desktop-ui/manifest.json'],timeout=15)
 require(served==data,'UI_PUBLIC_MANIFEST_MISMATCH')
 return hashlib.sha256(data).hexdigest()

def web_unpack(path,destination,h):
 destination.mkdir(mode=0o755);seen=set();total=0
 with gzip.open(path,mode='rb')as archive:
  for item in tar_members(archive):
   p=safe_name(item.name);require(item.name not in seen,'WEB_DUPLICATE_MEMBER');seen.add(item.name)
   require(not item.pax_headers and(item.isdir()or item.isfile()and item.type in(tarfile.REGTYPE,tarfile.AREGTYPE)),'WEB_MEMBER_TYPE_REFUSED')
   require(len(seen)<=20000,'WEB_MEMBER_COUNT_REFUSED');total+=item.size;require(total<=MAX_WEB,'WEB_EXPANSION_LIMIT')
   target=destination/str(p)
   if item.isdir():target.mkdir(mode=0o755,parents=True,exist_ok=True);continue
   target.parent.mkdir(mode=0o755,parents=True,exist_ok=True)
   with target.open('xb')as out:copy_exact(archive,out,item.size)
   target.chmod(0o644)
 require((destination/'index.html').is_file()and(destination/'version.json').is_file(),'WEB_ENTRYPOINT_MISSING')
 version=decode((destination/'version.json').read_bytes());require(version.get('version')==h['version']and version.get('buildSha')==h['sourceSha'],'WEB_VERSION_MISMATCH')
 scripts=list((destination/'assets').glob('http-*.js'));require(0<len(scripts)<=4,'WEB_HTTP_ASSET_MISSING')
 good=False
 for script in scripts:
  text=script.read_text();require(script.stat().st_size<=4*1024**2,'WEB_HTTP_ASSET_TOO_LARGE')
  # Inspect the configured-base resolver adjacent to the actual desktop API
  # transport. Other assets legitimately link to Production desktop downloads.
  position=text.find('getApiBaseUrl');require(position>=0,'WEB_HTTP_TRANSPORT_MISSING')
  prefix=text[max(0,position-1200):position]
  if re.search(r'return\s*[\w$]+\([`\"\']/api[`\"\']\s*,',prefix):good=True
 require(good,'WEB_API_BASE_NOT_RELATIVE')
 environment_proved=False
 for script in (destination/'assets').glob('*.js'):
  if script.stat().st_size>16*1024**2:continue
  source=script.read_text()
  pattern=r'Object\.freeze\(\{environment:([`"\'])shukezhinao-prod\1,mode:([`"\'])production\2,buildSha:([`"\'])'+re.escape(h['sourceSha'])+r'\3,'
  if re.search(pattern,source):environment_proved=True
 require(environment_proved,'WEB_PRODUCTION_ENVIRONMENT_MISMATCH')
 web_permissions(destination)
 ui=desktop_ui_candidate(destination,h,incoming=True)
 require(version.get('desktopUiSha256')==(decode(ui)['sha256']if ui else None),'UI_WEB_BINDING_MISMATCH')
 return{'files':len(seen),'bytes':total,'apiBase':'/api','version':version['version'],'buildSha':version['buildSha']}
def web_permissions(destination):
 # Explicit chmod is required: receiver umask 077 intentionally protects all
 # other files, but nginx's unprivileged worker must traverse static bind dirs.
 require(destination.resolve()==destination and not destination.is_symlink(),'WEB_TREE_UNSAFE')
 paths=[destination];directories=[];files=[]
 for parent,dirs,names in os.walk(destination,followlinks=False):
  paths.extend(Path(parent)/name for name in dirs+names)
  require(len(paths)<=20001,'WEB_MEMBER_COUNT_REFUSED')
 for path in paths:
  info=path.lstat();require(info.st_uid==os.geteuid()and not path.is_symlink(),'WEB_TREE_UNSAFE')
  if stat.S_ISDIR(info.st_mode):directories.append(path)
  else:
   require(stat.S_ISREG(info.st_mode)and info.st_nlink==1,'WEB_TREE_UNSAFE');files.append(path)
 require(destination in directories,'WEB_TREE_UNSAFE')
 for path in directories:path.chmod(0o755)
 for path in files:path.chmod(0o644)
def log(data):
 if run_dir:
  with(run_dir/'private.log').open('ab')as f:f.write(data if isinstance(data,bytes)else data.encode())
def command(args,timeout=120,data=None):
 if client_cancelled.is_set()and not rolling_back:raise Refused(client_reason or'CLIENT_DISCONNECTED')
 process=subprocess.Popen(args,stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True,env=ops.fixed_env()if ops else{'PATH':'/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin','HOME':'/root','LANG':'C.UTF-8'})
 try:
  stdout,stderr=process.communicate(input=data,timeout=timeout)
 except BaseException:
  try:os.killpg(process.pid,signal.SIGTERM)
  except ProcessLookupError:pass
  try:stdout,stderr=process.communicate(timeout=15)
  except subprocess.TimeoutExpired:
   try:os.killpg(process.pid,signal.SIGKILL)
   except ProcessLookupError:pass
   stdout,stderr=process.communicate(timeout=5)
  if stderr:log(stderr)
  raise
 if stderr:log(stderr)
 require(process.returncode==0,'PRIVATE_COMMAND_FAILED');return stdout
def images_unpack(path,m,h):
 expanded=path.parent/'images.tar'
 with expanded.open('xb')as out:
  error=(path.parent/'private.log').open('ab')
  process=subprocess.Popen(['/usr/bin/zstd','-d','-c','--',str(path)],stdout=subprocess.PIPE,stderr=error)
  size=0
  try:
   for block in iter(lambda:process.stdout.read(1024*1024),b''):
    size+=len(block);require(size<=MAX_IMAGES,'IMAGE_EXPANSION_LIMIT');out.write(block)
   require(process.wait()==0,'IMAGE_DECOMPRESSION_FAILED')
  finally:
   if process.poll()is None:process.kill();process.wait()
   error.close()
 expected={v['tag']:v for v in m['images'].values()}
 with expanded.open('rb')as archive:
  members={}
  for member in tar_members(archive):
   safe_name(member.name);require(member.name not in members,'IMAGE_DUPLICATE_MEMBER');require(len(members)<20000,'IMAGE_MEMBER_COUNT_REFUSED')
   require(member.isdir()or member.isfile(),'IMAGE_MEMBER_TYPE_REFUSED')
   members[member.name]=(archive.tell(),member.size,member.isfile());archive.seek(member.size,1)
  def entry_bytes(name,limit):
   require(name in members,'IMAGE_MEMBER_MISSING');offset,size,regular=members[name];require(regular and 0<size<=limit,'IMAGE_METADATA_LIMIT');archive.seek(offset);value=archive.read(size);require(len(value)==size,'IMAGE_METADATA_TRUNCATED');return value
  entries=decode(entry_bytes('manifest.json',128*1024));require(isinstance(entries,list)and len(entries)==2,'IMAGE_MANIFEST_SET_REFUSED')
  actual=set();configs={}
  for entry in entries:
   tags=entry.get('RepoTags');require(isinstance(tags,list)and len(tags)==1 and tags[0]in expected,'IMAGE_TAG_SET_REFUSED');actual.add(tags[0])
   data=entry_bytes(entry['Config'],1024**2);require('sha256:'+hashlib.sha256(data).hexdigest()==expected[tags[0]]['id'],'IMAGE_CONFIG_ID_MISMATCH')
   value=decode(data);require(value.get('os')=='linux'and value.get('architecture')=='amd64'and value.get('config',{}).get('Labels',{}).get('org.opencontainers.image.revision')==h['sourceSha'],'IMAGE_REVISION_OR_PLATFORM_MISMATCH');configs[tags[0]]=value
  require(actual==set(expected),'IMAGE_TAG_SET_MISSING')
  if'index.json'in members:
   index=decode(entry_bytes('index.json',128*1024));require(len(index.get('manifests',[]))==2,'OCI_INDEX_SET_REFUSED')
   index_tags=set()
   for descriptor in index['manifests']:
    annotations=descriptor.get('annotations',{});tag=annotations.get('io.containerd.image.name')or annotations.get('org.opencontainers.image.ref.name')
    require(isinstance(tag,str)and tag.removeprefix('docker.io/')in expected,'OCI_INDEX_TAG_REFUSED');tag=tag.removeprefix('docker.io/')
    require(tag not in index_tags,'OCI_INDEX_DUPLICATE_TAG');index_tags.add(tag)
    digest=descriptor.get('digest');require(isinstance(digest,str)and re.fullmatch('sha256:[0-9a-f]{64}',digest),'OCI_MANIFEST_DIGEST_REFUSED')
    raw=entry_bytes('blobs/sha256/'+digest[7:],128*1024);require('sha256:'+hashlib.sha256(raw).hexdigest()==digest,'OCI_MANIFEST_HASH_MISMATCH')
    oci_manifest=decode(raw);require(oci_manifest.get('config',{}).get('digest')==expected[tag]['id'],'OCI_CONFIG_ID_MISMATCH')
    raw_config=entry_bytes('blobs/sha256/'+expected[tag]['id'][7:],1024**2);require('sha256:'+hashlib.sha256(raw_config).hexdigest()==expected[tag]['id'],'OCI_CONFIG_BLOB_HASH_MISMATCH')
   require(index_tags==set(expected),'OCI_INDEX_TAG_SET_MISSING')
 return expanded,configs
def image_equivalence(loaded,config,item,h):
 require(loaded.get('Os')==config.get('os')=='linux'and loaded.get('Architecture')==config.get('architecture')=='amd64','LOADED_IMAGE_PLATFORM_MISMATCH')
 require(loaded.get('Config')==config.get('config'),'LOADED_IMAGE_CONFIG_MISMATCH')
 require(config.get('rootfs',{}).get('type')=='layers'and loaded.get('RootFS',{}).get('Type')=='layers'and loaded.get('RootFS',{}).get('Layers')==config.get('rootfs',{}).get('diff_ids'),'LOADED_IMAGE_ROOTFS_MISMATCH')
 require(loaded['Config'].get('Labels',{}).get('org.opencontainers.image.revision')==h['sourceSha'],'LOADED_IMAGE_REVISION_MISMATCH')
 require(isinstance(loaded.get('Id'),str)and re.fullmatch('sha256:[0-9a-f]{64}',loaded['Id']),'LOADED_IMAGE_ID_INVALID')
 return{'sourceId':item['id'],'targetId':loaded['Id'],'configRootfsVerified':True,'normalizationVerified':loaded['Id']!=item['id'],'comparison':'complete-config-rootfs-platform-revision'}
def existing_image_policy(existing,config,item,h,before):
 try:
  image_equivalence(existing,config,item,h);return{'inactiveTagRebound':False}
 except Refused:
  tag=item['tag'];old_id=existing.get('Id')
  require(re.fullmatch(r'teaching-ai-production/(api|worker):'+re.escape(h['sourceSha']),tag)is not None,'INACTIVE_IMAGE_TAG_SCOPE_REFUSED')
  require(isinstance(old_id,str)and re.fullmatch('sha256:[0-9a-f]{64}',old_id),'INACTIVE_IMAGE_ID_INVALID')
  require(((existing.get('Config')or{}).get('Labels')or{}).get('org.opencontainers.image.revision')==h['sourceSha'],'INACTIVE_IMAGE_REVISION_MISMATCH')
  require(any(value.removeprefix('docker.io/')==tag for value in existing.get('RepoTags',[])if isinstance(value,str)),'INACTIVE_IMAGE_TAG_SCOPE_REFUSED')
  for container in before.values():
   reference=container.get('Config',{}).get('Image','')
   require(reference.removeprefix('docker.io/')!=tag and container.get('Image')!=old_id,'ACTIVE_IMAGE_TAG_COLLISION')
  # docker load may repoint this unused tag, but no old image ID is deleted.
  return{'inactiveTagRebound':True,'previousTargetId':old_id}
def artifact_directory(h):
 RELEASES.mkdir(mode=0o700,exist_ok=True);require(RELEASES.resolve()==RELEASES and RELEASES.stat().st_uid==os.geteuid(),'RELEASE_DIRECTORY_UNSAFE');source=RELEASES/h['sourceSha']
 require(not source.is_symlink(),'RELEASE_DIRECTORY_UNSAFE');source.mkdir(mode=0o700,exist_ok=True)
 require(source.resolve()==source and source.is_dir()and source.stat().st_uid==os.geteuid(),'RELEASE_DIRECTORY_UNSAFE')
 return source/h['bundleSha256']
@contextlib.contextmanager
def release_lock():
 fd=os.open('/run/lock/teaching-production-release.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
 s=os.fstat(fd);require(s.st_uid==0 and stat.S_ISREG(s.st_mode)and stat.S_IMODE(s.st_mode)==0o600,'RELEASE_LOCK_UNSAFE')
 try:
  try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
  except BlockingIOError:raise Refused('ANOTHER_RELEASE_ACTIVE')
  yield
 finally:os.close(fd)
def initialize(action=None):
 global ops
 require(os.geteuid()==0 and ROOT.resolve()==ROOT and OPS.resolve()==OPS and ROOT.stat().st_uid==0,'TARGET_SCOPE_REFUSED')
 require_host_ready(allow_diagnostics=action in('verify','capacity','diagnostics','release-status'))
 private(OPS/'receiver.py');private(ROOT/'operations/startup/production-ops.py')
 spec=importlib.util.spec_from_file_location('production_ops',ROOT/'operations/startup/production-ops.py');ops=importlib.util.module_from_spec(spec);spec.loader.exec_module(ops)
 ops.fixed_env()
def require_host_ready(allow_diagnostics=False):
 marker=STATE/'codex-host-install.pending.json'
 require(not(marker.exists()or marker.is_symlink()),'CODEX_HOST_INSTALLATION_RECOVERY_REQUIRED')
 marker=STATE/'api-drain-install.pending.json'
 require(not(marker.exists()or marker.is_symlink()),'API_DRAIN_INSTALLATION_RECOVERY_REQUIRED')
 if allow_diagnostics:return
 marker=STATE/'api-drain.pending.json'
 require(not(marker.exists()or marker.is_symlink()),'API_DRAIN_RECOVERY_REQUIRED')
 marker=STATE/'release-operation.pending.json'
 require(not(marker.exists()or marker.is_symlink()),'RELEASE_OPERATION_RECOVERY_REQUIRED')
 marker=STATE/'release-admission.pending.json'
 require(not(marker.exists()or marker.is_symlink()),'RELEASE_ADMISSION_RECOVERY_REQUIRED')
 marker=STATE/'maintenance-gate.pending.json'
 require(not(marker.exists()or marker.is_symlink()),'RELEASE_ADMISSION_RECOVERY_REQUIRED')

def process_identity():
 boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
 require(re.fullmatch('[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}',boot),'RELEASE_OPERATION_BOOT_REFUSED')
 raw=Path('/proc',str(os.getpid()),'stat').read_text();start=int(raw[raw.rfind(')')+2:].split()[19])
 return{'bootId':boot,'ownerPid':os.getpid(),'ownerStart':start}

def sync_directory(path):
 fd=os.open(path,os.O_RDONLY|os.O_CLOEXEC)
 try:os.fsync(fd)
 finally:os.close(fd)

def release_operation_create(h,value,before):
 path=STATE/'release-operation.pending.json'
 require(not(path.exists()or path.is_symlink()),'RELEASE_OPERATION_RECOVERY_REQUIRED')
 identities={}
 for name in ('api','worker-general','worker-ppt'):
  item=before[name]
  require(re.fullmatch('[0-9a-f]{64}',item['Id'])and re.fullmatch('sha256:[0-9a-f]{64}',item['Image'])and
          isinstance(item['State']['StartedAt'],str),'RELEASE_OPERATION_IDENTITY_REFUSED')
  identities[name]={'id':item['Id'],'image':item['Image'],'startedAt':item['State']['StartedAt']}
 data={'schemaVersion':1,'operationId':uuid.uuid4().hex,'sourceSha':h['sourceSha'],'version':h['version'],
       'bundleBytes':h['bundleBytes'],'bundleSha256':h['bundleSha256'],
       'previousSourceSha':value['buildSha'],'containers':identities,'phase':'prepared',**process_identity()}
 path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
 require(path.parent.resolve()==path.parent and path.parent.stat().st_uid==0,'RELEASE_OPERATION_DIRECTORY_UNSAFE')
 fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
 with os.fdopen(fd,'w')as stream:json.dump(data,stream,sort_keys=True,separators=(',',':'));stream.write('\n');stream.flush();os.fsync(stream.fileno())
 sync_directory(path.parent);return data

def release_operation_phase(data,phase):
 allowed=('api_stop_requested','api_stopped','worker_stop_requested','workers_stopped','migration_started',
          'activation_started','verification_started','rollback_started','manual_recovery')
 require(phase in allowed,'RELEASE_OPERATION_PHASE_REFUSED')
 path=STATE/'release-operation.pending.json';private(path);current=decode(path.read_bytes())
 require(isinstance(current,dict)and current.get('operationId')==data['operationId']and
         all(current.get(k)==v for k,v in process_identity().items()),'RELEASE_OPERATION_OWNER_CHANGED')
 current['phase']=phase;atomic(path,current);sync_directory(path.parent);return current

def release_operation_clear(data):
 path=STATE/'release-operation.pending.json';private(path);current=decode(path.read_bytes())
 require(isinstance(current,dict)and current.get('operationId')==data['operationId']and
         all(current.get(k)==v for k,v in process_identity().items()),'RELEASE_OPERATION_OWNER_CHANGED')
 path.unlink();sync_directory(path.parent)

def record_failed_operation(operation,result,target,private_run):
 # The marker is the only durable warning until the failure receipt commits.
 # A crash/write failure at any earlier point must leave it in place. Persist
 # the package-scoped record first so another package cannot hide this result.
 for path in(target/'failure-receipt.json',STATE/'last-failure.json',private_run/'failure-receipt.json'):
  atomic(path,result);sync_directory(path.parent)
 if result.get('configurationRollbackSucceeded')is True:release_operation_clear(operation)

def api_drain_module():
 filename=OPS/'api_drain.py';private(filename)
 spec=importlib.util.spec_from_file_location('production_api_drain',filename)
 module=importlib.util.module_from_spec(spec)
 exec(compile(filename.read_bytes(),str(filename),'exec'),module.__dict__)
 require(callable(getattr(module,'Fence',None)),'API_DRAIN_HELPER_REQUIRED')
 return module

def claim_force_resume(h,value,api,registry):
 path=STATE/'api-force-stop-once.json'
 if not(path.exists()or path.is_symlink()):return None
 private(path);info=path.lstat();require(info.st_nlink==1 and info.st_size<=4096,'FORCE_RESUME_AUTH_REFUSED')
 auth=decode(path.read_bytes())
 expected={'schemaVersion','action','nonce','bootId','sourceSha','version','bundleSha256','bundleBytes','previousTicketSha256','previousSourceSha','apiId','apiImage','apiStartedAt','expiresAt'}
 require(isinstance(auth,dict)and set(auth)==expected and type(auth['schemaVersion'])is int and auth['schemaVersion']==1 and
         auth['action']=='one-shot-resume-force-stop'and re.fullmatch('[0-9a-f]{32}',auth['nonce']) and
         auth['sourceSha']==h['sourceSha']and auth['version']==h['version']and
         type(auth['bundleBytes'])is int and auth['bundleBytes']==h['bundleBytes'] and
         auth['bundleSha256']==h['bundleSha256'] and
         auth['previousSourceSha']==value['buildSha']and auth['bootId']==process_identity()['bootId']and
         auth['apiId']==api['Id']and auth['apiImage']==api['Image']and auth['apiStartedAt']==api['State']['StartedAt']and
         type(auth['expiresAt'])is int and time.time()<auth['expiresAt']<=time.time()+1800 and
         isinstance(registry,dict)and registry.get('transport')=='registry'and
         registry.get('bundleBytes')==auth['bundleBytes']and registry.get('bundleSha256')==auth['bundleSha256']and
         re.fullmatch('[0-9a-f]{32}',registry.get('previousTransferTicket','')) and
         isinstance(auth['previousTicketSha256'],str) and re.fullmatch('[0-9a-f]{64}',auth['previousTicketSha256']) and
         hashlib.sha256(registry['previousTransferTicket'].encode()).hexdigest()==auth['previousTicketSha256'],
         'FORCE_RESUME_AUTH_REFUSED')
 claimed=STATE/('api-force-stop-used-'+auth['nonce']+'.json')
 require(not(claimed.exists()or claimed.is_symlink()),'FORCE_RESUME_AUTH_USED')
 os.rename(path,claimed);sync_directory(STATE)
 return {'expiresAt':auth['expiresAt'],'nonce':auth['nonce']}

def stop_api_guarded(api,on_stop=lambda:None,force_expires_at=None,pre_stop=lambda:None,on_request=lambda:None):
 helper=api_drain_module()
 def check_cancel():
  if client_cancelled.is_set()and not rolling_back:raise Refused(client_reason or'CLIENT_DISCONNECTED')
 try:
  with helper.Fence(api,check_cancel=check_cancel,force_expires_at=force_expires_at)as fence:
   pre_stop()
   on_request()
   fence.stop(on_stop)
 except helper.DrainError as error:raise Refused(str(error))from None
def current():
 ops.preflight();containers=ops.inspect();web=containers['web'];mounts=[x for x in web['Mounts']if x['Destination']=='/usr/share/nginx/html']
 require(len(mounts)==1 and mounts[0]['Type']=='bind'and mounts[0]['RW']is False,'CURRENT_WEB_MOUNT_REFUSED')
 source=Path(mounts[0]['Source']);require(source.resolve()==source and source.is_relative_to(ROOT),'CURRENT_WEB_SOURCE_REFUSED')
 value=decode((source/'version.json').read_bytes());require(isinstance(value.get('version'),str)and re.fullmatch('[0-9a-f]{40}',value.get('buildSha','')),'CURRENT_WEB_VERSION_INVALID')
 return value,containers
def read_state(name):
 path=STATE/name
 if not path.exists():return{}
 private(path);return decode(path.read_bytes())

def exam_mount_attached(api):
 mounts=[mount for mount in api.get('Mounts',[]) if mount.get('Destination')==EXAM_GATEWAY_MOUNT]
 if not mounts and not(EXAM_BINDING.exists() or EXAM_BINDING.is_symlink()):return False
 require(len(mounts)==1 and mounts[0].get('Type')=='bind' and mounts[0].get('Source')==EXAM_GATEWAY_SOURCE and
         mounts[0].get('RW')is False,'EXAM_PREFLIGHT_GATEWAY_MOUNT_CHANGED')
 return True

def exam_config():
 path=EXAM_BINDING;parent=path.parent
 try:
  private(path)
  info=parent.lstat()
  require(parent.resolve()==parent and stat.S_ISDIR(info.st_mode) and info.st_uid==info.st_gid==0 and
          info.st_mode&0o022==0 and path.stat().st_size<=8192,'EXAM_PREFLIGHT_BINDING_UNSAFE')
  config=decode(path.read_bytes())
 except OSError:raise Refused('EXAM_PREFLIGHT_BINDING_UNAVAILABLE')from None
 require(isinstance(config,dict) and set(config)==EXAM_PINS|{'owner_email','db_password'} and
         all(isinstance(value,str) for value in config.values()),'EXAM_PREFLIGHT_BINDING_UNSAFE')
 return config

def exam_importer_hash(argv):
 output=command(DOCKER+argv+['/usr/bin/sha256sum',EXAM_IMPORTER],timeout=15)
 match=re.fullmatch(rb'([0-9a-f]{64})  '+re.escape(EXAM_IMPORTER.encode())+rb'\n',output)
 require(match is not None,'EXAM_PREFLIGHT_IMPORTER_UNVERIFIED')
 return match[1].decode('ascii')

def exam_pins(ref,image_id,revision,importer):
 require(re.fullmatch(EXAM_IMAGE_REF,ref) and re.fullmatch('sha256:[0-9a-f]{64}',image_id) and
         re.fullmatch('[0-9a-f]{40}',revision) and re.fullmatch('[0-9a-f]{64}',importer),
         'EXAM_PREFLIGHT_ARTIFACT_UNVERIFIED')
 return dict(api_image=ref,api_image_id=image_id,api_revision=revision,importer_sha256=importer)

def live_exam_pins(api,revision,image_id):
 require(exam_mount_attached(api),'EXAM_PREFLIGHT_GATEWAY_MOUNT_CHANGED')
 labels=api.get('Config',{}).get('Labels',{})
 identity=api.get('Id','')
 require(re.fullmatch('[0-9a-f]{64}',identity) and api.get('State',{}).get('Running') is True and
         api.get('Image')==image_id and labels.get('com.docker.compose.project')==PROJECT and
         labels.get('com.docker.compose.service')=='api' and labels.get('org.opencontainers.image.revision')==revision,
         'EXAM_PREFLIGHT_RUNNING_API_MISMATCH')
 return exam_pins(api['Config'].get('Image',''),image_id,revision,exam_importer_hash(['exec',identity]))

def exam_expected_current(value,api):
 if not exam_mount_attached(api):return None
 receipt=read_state('last-success.json')
 verification=receipt.get('verification',{})
 require(receipt.get('status')=='deployed' and receipt.get('sourceSha')==value['buildSha'] and
         receipt.get('version')==value['version'] and verification.get('healthy') is True,
         'EXAM_PREFLIGHT_PREVIOUS_RECEIPT_MISMATCH')
 return live_exam_pins(api,value['buildSha'],verification.get('images',{}).get('api',{}).get('targetId',''))

def verify_exam_binding(expected):
 config=exam_config()
 require(all(config[key]==value for key,value in expected.items()),'EXAM_PREFLIGHT_BINDING_MISMATCH')

def prepare_exam_binding(value,before,h,manifest,proofs):
 previous=exam_expected_current(value,before['api'])
 if previous is None:return None
 verify_exam_binding(previous)
 ref=manifest['images']['api']['tag'];image_id=proofs['api']['targetId']
 require(re.fullmatch(EXAM_IMAGE_REF,ref) and re.fullmatch('sha256:[0-9a-f]{64}',image_id),
         'EXAM_PREFLIGHT_ARTIFACT_UNVERIFIED')
 importer=exam_importer_hash(['run','--rm','--pull','never','--network','none','--read-only',
                             '--user','65534:65534','--cap-drop','ALL','--security-opt','no-new-privileges',
                             '--memory','64m','--pids-limit','16','--entrypoint','/usr/bin/env',image_id])
 return previous,exam_pins(ref,image_id,h['sourceSha'],importer)

def apply_exam_binding(expected,alternate):
 fd=os.open(EXAM_WORKER_LOCK,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
 with os.fdopen(fd,'rb') as lock:
  info=os.fstat(lock.fileno())
  require(stat.S_ISREG(info.st_mode) and info.st_uid==info.st_gid==0 and stat.S_IMODE(info.st_mode)==0o600,
          'EXAM_PREFLIGHT_WORKER_LOCK_UNSAFE')
  deadline=time.monotonic()+15
  while True:
   try:fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB);break
   except BlockingIOError:
    require(time.monotonic()<deadline,'EXAM_PREFLIGHT_WORKER_BUSY');time.sleep(.2)
  current=exam_config();observed={key:current[key] for key in EXAM_PINS}
  require(observed in (expected,alternate),'EXAM_PREFLIGHT_BINDING_CHANGED')
  if observed!=expected:
   atomic(EXAM_BINDING,{**current,**expected});sync_directory(EXAM_BINDING.parent)
  verify_exam_binding(expected)

def bind_exam_to_live(expected,alternate):
 api=ops.inspect()['api']
 require(live_exam_pins(api,expected['api_revision'],expected['api_image_id'])==expected,
         'EXAM_PREFLIGHT_ARTIFACT_MISMATCH')
 apply_exam_binding(expected,alternate)

def optional_record(path):
 # Unlike a best-effort log read, a missing symlink is an identity failure.
 if not(path.exists()or path.is_symlink()):return None
 private(path);value=decode(path.read_bytes());require(isinstance(value,dict),'RELEASE_STATUS_RECORD_INVALID');return value

def package_identity(h):
 if'previousTransferTicket'not in h:return{key:h[key]for key in('sourceSha','version','bundleBytes','bundleSha256')}
 ticket=h['previousTransferTicket'];record=optional_record(OPS/'transfers'/(ticket+'.json'))
 require(record is not None,'TRANSFER_TICKET_NOT_FOUND')
 require(type(record.get('schemaVersion'))is int and record['schemaVersion']==1 and type(record.get('used'))is bool and
         record.get('scope')=='teaching-production'and record.get('ticket')==ticket and
         record.get('sourceRepository')==SOURCE and all(record.get(k)==h[k]for k in('sourceSha','version')),
         'TRANSFER_TICKET_IDENTITY_MISMATCH')
 require(type(record.get('bundleBytes'))is int and 0<record['bundleBytes']<=MAX_BUNDLE and
         isinstance(record.get('bundleSha256'),str)and re.fullmatch('[0-9a-f]{64}',record['bundleSha256']),
         'TRANSFER_TICKET_IDENTITY_MISMATCH')
 return{key:record[key]for key in('sourceSha','version','bundleBytes','bundleSha256')}

def verified_receipt(identity,receipt):
 require(all(key in receipt for key in identity),'RELEASE_RECEIPT_IDENTITY_MISSING')
 require(all(receipt[key]==value for key,value in identity.items())and receipt.get('status')=='deployed',
         'RELEASE_RECEIPT_IDENTITY_MISMATCH')
 value,containers=current()
 require(value['version']==identity['version']and value['buildSha']==identity['sourceSha'],'RELEASE_NO_LONGER_CURRENT')
 snapshot=ops.snapshot();require(snapshot.get('healthy')is True,'TARGET_UNHEALTHY')
 verification=receipt.get('verification',{});proofs=verification.get('images',{})
 require(verification.get('healthy')is True and isinstance(proofs,dict)and all(kind in proofs for kind in('api','worker')),
         'RELEASE_RECEIPT_VERIFICATION_MISSING')
 for service,kind in(('api','api'),('worker-general','worker'),('worker-ppt','worker')):
  proof=proofs[kind];require(isinstance(proof,dict)and isinstance(proof.get('targetId'),str)and
                           containers[service]['Image']==proof['targetId'],'RUNNING_IMAGE_ID_MISMATCH')
 exam_bound=exam_mount_attached(containers['api'])
 if exam_bound:verify_exam_binding(live_exam_pins(containers['api'],identity['sourceSha'],proofs['api']['targetId']))
 target=RELEASES/identity['sourceSha']/identity['bundleSha256']
 mounts=[mount for mount in containers['web'].get('Mounts',[])if mount.get('Destination')=='/usr/share/nginx/html']
 require(len(mounts)==1 and mounts[0].get('Source')==str(target/'web-dist')and mounts[0].get('RW')is False,
         'CURRENT_WEB_MOUNT_REFUSED')
 if'codex-runtime'in proofs:
  require(containers.get('codex-agent-runtime',{}).get('Image')==proofs['codex-runtime'].get('targetId'),'RUNNING_CODEX_IMAGE_ID_MISMATCH')
  metadata=optional_record(target/'manifest.json');require(metadata is not None and isinstance(metadata.get('runtime'),dict),'RELEASE_RECEIPT_VERIFICATION_MISSING')
  ops.codex_module().probe(ops.codex_context(),containers['api']['Id'],metadata['runtime'])
 response=decode(command(['/usr/bin/curl','--silent','--show-error','--fail','--max-time','10','http://127.0.0.1:28080/version.json'],timeout=15))
 require(response.get('version')==identity['version']and response.get('buildSha')==identity['sourceSha'],'PUBLIC_WEB_VERSION_MISMATCH')
 if 'desktopUiSha256'in verification:
  require(response.get('desktopUiSha256')==verification['desktopUiSha256'],'UI_WEB_BINDING_MISMATCH')
  data=command(['/usr/bin/curl','--silent','--show-error','--fail','--max-time','10','--max-filesize','16384',
                'http://127.0.0.1:28080/desktop-ui/manifest.json'],timeout=15)
  require(hashlib.sha256(data).hexdigest()==verification.get('desktopUiManifestHash'),'UI_PUBLIC_MANIFEST_MISMATCH')
 return{'healthy':True,'version':identity['version'],'sourceSha':identity['sourceSha'],
        **({'desktopUiSha256':verification['desktopUiSha256']}if 'desktopUiSha256'in verification else{}),
        'imagesVerified':len(proofs),'webSourceVerified':True,'checkedAt':utc(),
        **({'pastExamPreflightBindingVerified':True}if exam_bound else{})}

def receipt_time(receipt,key):
 value=receipt.get(key);require(isinstance(value,str),'RELEASE_RECEIPT_ORDER_UNCERTAIN')
 try:moment=dt.datetime.fromisoformat(value.replace('Z','+00:00'))
 except Exception:raise Refused('RELEASE_RECEIPT_ORDER_UNCERTAIN')
 require(moment.tzinfo is not None,'RELEASE_RECEIPT_ORDER_UNCERTAIN');return moment

def restored_legacy_drain_failure(record,identity):
 # Old receivers recorded source-level failures without package hashes. Only
 # their complete, confirmed pre-migration drain rollback can be reconciled.
 fields={'status','code','causeCode','rollbackCauseCode','phase','sourceSha','version','snapshotId',
         'configurationRollbackSucceeded','databaseAutomaticallyRestored','migrationStarted',
         'migrationSucceeded','manualDatabaseReviewRequired','failedAt'}
 if not isinstance(record,dict)or set(record)!=fields:return False
 if not(all(record.get(key)==identity[key]for key in('sourceSha','version'))and
        record['status']=='failed'and record['code']=='DEPLOY_FAILED_ROLLBACK_RESTORED'and
        record['causeCode']in('CLIENT_DISCONNECTED','API_DRAIN_CONNECTION_TIMEOUT')and record['phase']=='drain'and
        record['rollbackCauseCode']is None and record['snapshotId']is None and
        record['configurationRollbackSucceeded']is True and record['databaseAutomaticallyRestored']is False and
        record['migrationStarted']is False and record['migrationSucceeded']is False and
        record['manualDatabaseReviewRequired']is False):return False
 try:receipt_time(record,'failedAt')
 except Refused:return False
 return True

def newest_receipt(local,global_record,identity,time_key):
 if global_record is not None and all(global_record.get(key)==identity[key]for key in('sourceSha','version')):
  if not all(key in global_record for key in identity):
   require(time_key=='failedAt'and restored_legacy_drain_failure(global_record,identity),'RELEASE_RECEIPT_IDENTITY_MISSING')
   # This is still a failure, never a package success. Do not let an unbound
   # source-level record hide any package-specific failure or migration review.
   return local if local is not None else global_record
  if all(global_record.get(key)==value for key,value in identity.items()):
   if local is None or receipt_time(global_record,time_key)>receipt_time(local,time_key):return global_record
 return local

def pending_owner_active(record):
 if not isinstance(record,dict)or type(record.get('ownerPid'))is not int or record['ownerPid']<=1 or type(record.get('ownerStart'))is not int:return False
 try:
  if record.get('bootId')!=process_identity()['bootId']:return False
  raw=Path('/proc',str(record['ownerPid']),'stat').read_text()
  return int(raw[raw.rfind(')')+2:].split()[19])==record['ownerStart']
 except Exception:return False

def release_status(h):
 """Read only: never create artifact directories, consume tickets or clear guards."""
 global phase
 phase='release-status'
 identity=package_identity(h);result={'status':'release_status',**identity,'state':'absent','recoveryRequired':False}
 operation=optional_record(STATE/'release-operation.pending.json')
 for name in('api-drain.pending.json','release-operation.pending.json','release-admission.pending.json','maintenance-gate.pending.json','codex-configuration.pending.json'):
  pending=operation if name=='release-operation.pending.json'else optional_record(STATE/name)
  if pending is not None:
   allowed=('prepared','api_stop_requested','api_stopped','worker_stop_requested','workers_stopped','migration_started',
            'activation_started','verification_started','rollback_started','manual_recovery','active','stop_requested',
            'stop_started','stop_complete','stop_uncertain','stop_cancelled','cleaning','rules_removed')
   return{**result,'state':'pending','recoveryRequired':True,'ownerActive':pending_owner_active(operation),
          'phase':pending.get('phase')if pending.get('phase')in allowed else'unknown'}
 target=RELEASES/identity['sourceSha']/identity['bundleSha256']
 receipt=optional_record(target/'deployment-receipt.json')
 if receipt is not None:
  require(all(key in receipt for key in identity),'RELEASE_RECEIPT_IDENTITY_MISSING')
  require(all(receipt.get(key)==value for key,value in identity.items()),'RELEASE_RECEIPT_IDENTITY_MISMATCH')
 receipt=newest_receipt(receipt,optional_record(STATE/'last-success.json'),identity,'deployedAt')
 failure=optional_record(target/'failure-receipt.json')
 if failure is not None:
  require(all(failure.get(key)==value for key,value in identity.items())or restored_legacy_drain_failure(failure,identity),
          'RELEASE_RECEIPT_IDENTITY_MISMATCH')
 failure=newest_receipt(failure,optional_record(STATE/'last-failure.json'),identity,'failedAt')
 if failure is not None and(receipt is None or receipt_time(failure,'failedAt')>=receipt_time(receipt,'deployedAt')):
  return{**result,'state':'failed','recoveryRequired':failure.get('configurationRollbackSucceeded')is not True or
          failure.get('manualDatabaseReviewRequired')is True}
 if receipt is not None:
  return{**result,'state':'deployed','verification':verified_receipt(identity,receipt)}
 staged=optional_record(target/'stage-receipt.json')
 if staged is not None:
  require(all(staged.get(key)==value for key,value in identity.items()),'RELEASE_RECEIPT_IDENTITY_MISMATCH')
  return{**result,'state':'staged'}
 return result
def version_compare(left,right):
 def parts(version):
  main,_,pre=version.split('+',1)[0].partition('-');return tuple(int(x)for x in main.split('.')),pre.split('.')if pre else[]
 lc,lp=parts(left);rc,rp=parts(right)
 if lc!=rc:return 1 if lc>rc else-1
 if not lp or not rp:return (1 if not lp else-1)if lp!=rp else 0
 for a,b in zip(lp,rp):
  if a==b:continue
  if a.isdigit()and b.isdigit():return 1 if int(a)>int(b)else-1
  if a.isdigit()!=b.isdigit():return-1 if a.isdigit()else 1
  return 1 if a>b else-1
 return (len(lp)>len(rp))-(len(lp)<len(rp))
def version_policy(h,current):
 comparison=version_compare(h['version'],current['version']);require(comparison>=0,'VERSION_REGRESSION_REFUSED')
 if h.get('allowSameVersionSourceChange'):
  require(h['version']==current['version']and h.get('expectedCurrentSourceSha')==current['buildSha'],'SAME_VERSION_CURRENT_SOURCE_CHANGED')
 require(comparison>0 or h['sourceSha']==current['buildSha']or h.get('allowSameVersionSourceChange')is True,'VERSION_SOURCE_COLLISION')
def initial_handler():
 path=OPS/'initial-activation.py';private(path)
 spec=importlib.util.spec_from_file_location('production_initial_activation',path);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
 return module,module.Context(globals())
def require_release_disk(bundle_bytes):
 value=capacity_report(bundle_bytes)
 require(value['releaseReady'],'INSUFFICIENT_RELEASE_DISK')
 return{'status':'build_ready','availableBytes':value['availableBytes'],'requiredBytes':value['requiredBytes'],'capacity':value}
def capacity_report(bundle_bytes=12000):
 module=sibling_module('release_capacity')
 info=decode(command(DOCKER+['info','--format','{{json .DockerRootDir}}'],timeout=15))
 require(isinstance(info,str)and info.startswith('/')and'\x00'not in info,'CAPACITY_DOCKER_ROOT_INVALID')
 try:return module.collect_capacity(OPS,Path(info),bundle_bytes)
 except ValueError:raise Refused('CAPACITY_FILESYSTEM_INVALID')from None
def admission_request(context,action,**extra):
 request={key:context[key]for key in('operationId','generation','ownerToken')}
 try:return context['module'].dispatch(dict(request,action=action,**extra))
 except context['module'].GateRefused as error:
  # Raw helper output and the owner token are never receiver/public diagnostics.
  admission_log_failure(error)
  raise Refused('RELEASE_ADMISSION_CONTROL_FAILED')from None
def admission_log_failure(error):
 code=getattr(error,'code','GATE_CONTROL_FAILED')
 if not isinstance(code,str)or re.fullmatch('(?:GATE|DEPLOYMENT_ADMISSION)_[A-Z_]{1,80}',code)is None:code='GATE_CONTROL_FAILED'
 log(('admission-control code='+code+'\n').encode())
def admission_release(context):
 if context is None or context.get('released'):return
 release_phase('gate-release')
 response=admission_request(context,'release_after_healthy',evidence={
  'healthy':True,'servicesRestored':True,'migrationReviewRequired':False})
 require(response.get('status')=='ok'and response.get('state')=='accepting'and response.get('operationId')is None and
         str(response.get('generation'))==context['generation'],'RELEASE_ADMISSION_RELEASE_UNCONFIRMED')
 marker=STATE/'release-admission.pending.json';record=optional_record(marker)
 require(record is not None and all(record.get(key)==context[key]for key in('operationId','generation','ownerToken')),
         'RELEASE_ADMISSION_OWNER_CHANGED')
 marker.unlink();sync_directory(marker.parent);context['released']=True
def admission_quiesce(h):
 module=sibling_module('maintenance_gate')
 try:sample=module.dispatch({'action':'status'})
 except module.GateRefused as error:
  admission_log_failure(error);raise Refused('RELEASE_ADMISSION_CONTROL_FAILED')from None
 if sample.get('status')=='unsupported':
  require(sample.get('code')in('GATE_NOT_INSTALLED','DEPLOYMENT_ADMISSION_DISABLED'),'RELEASE_ADMISSION_CAPABILITY_INVALID')
  return None
 capabilities=sample.get('capabilities',{})
 require(sample.get('status')=='ok'and capabilities.get('protocolVersion')==2 and
         capabilities.get('reversibleHttpAdmission')is True,'RELEASE_ADMISSION_CAPABILITY_INVALID')
 try:lease=module.dispatch({'action':'acquire','reason':'release','owner':'ci-release-'+h['sourceSha'][:12]+'-'+uuid.uuid4().hex,
                           'sourceSha':h['sourceSha'],'version':h['version']})
 except module.GateRefused as error:
  admission_log_failure(error);raise Refused('RELEASE_ADMISSION_CONTROL_FAILED')from None
 require(isinstance(lease,dict)and lease.get('status')=='ok'and isinstance(lease.get('operationId'),str)and
         re.fullmatch('[A-Za-z0-9_-]{1,128}',lease['operationId'])and isinstance(lease.get('generation'),str)and
         re.fullmatch('[0-9]{1,20}',lease['generation'])and isinstance(lease.get('ownerToken'),str)and
         re.fullmatch('[A-Za-z0-9_-]{32,256}',lease['ownerToken']),'RELEASE_ADMISSION_OWNER_INVALID')
 context={key:lease[key]for key in('operationId','generation','ownerToken')}
 context.update(module=module,migrationStarted=False,released=False)
 marker=STATE/'release-admission.pending.json'
 require(not(marker.exists()or marker.is_symlink()),'RELEASE_ADMISSION_RECOVERY_REQUIRED')
 try:
  atomic(marker,{**{key:context[key]for key in('operationId','generation','ownerToken')},
                 'schemaVersion':1,'sourceSha':h['sourceSha'],'version':h['version'],'phase':'quiescing'})
  sync_directory(marker.parent)
  release_phase('gate-quiesce');admission_request(context,'begin_quiesce')
  release_phase('gate-await');drained=admission_request(context,'await_quiescent',timeoutSeconds=900)
  require(drained.get('quiescent')is True,'RELEASE_ADMISSION_NOT_QUIESCENT')
  return context
 except BaseException:
  try:admission_release(context)
  except Exception:pass # Preserve both the owner journal and closed gate for explicit reconciliation.
  raise
@contextlib.contextmanager
def admission_scope(h):
 context=admission_quiesce(h)
 failed=False
 try:yield context
 except BaseException:
  failed=True;raise
 finally:
  # Pre-migration cancellation/failure may reopen only after the host helper proves actual restored health.
  if context is not None and not context['released']and not context['migrationStarted']:
   try:admission_release(context)
   except Exception:
    if not failed:raise
def build_preflight(h):
 global phase
 phase='build-preflight'
 # Registry manifests are bounded to 12000 bytes by tencent_registry.prepare;
 # COS transfers are bounded by MAX_RELAY. No build size is guessed here.
 return require_release_disk(12000 if h['backend']=='cnb'else MAX_RELAY)
def verify(h):
 if ops.fixed_env()['PRODUCTION_ACTIVATED']=='false':
  ready=ops.bootstrap_ready();ready['initialActivationReady']=False
  if(ROOT/'operations/cutover/initial-activation.gate.json').exists():
   try:
    handler,context=initial_handler();gate=handler.gate(context)
    ready.update(initialActivationReady=True,initialGateId=gate['gateId'],initialBundleBytes=gate['bundleBytes'],initialBundleSha256=gate['bundleSha256'])
   except Exception as error:ready['initialActivationCode']=str(error)if isinstance(error,Refused)else'INITIAL_GATE_INVALID'
  return{'status':'verified',**ready,'lastAttemptedVersion':ready['version']}
 value,containers=current();attempt=read_state('last-attempt.json')
 try:healthy=ops.snapshot().get('healthy')is True
 except Exception:raise Refused('TARGET_UNHEALTHY')
 require(healthy,'TARGET_UNHEALTHY')
 exam_expected=exam_expected_current(value,containers['api'])
 if exam_expected is not None:verify_exam_binding(exam_expected)
 return{'status':'verified','version':value['version'],'currentSourceSha':value['buildSha'],'lastAttemptedVersion':attempt.get('version',value['version']),'configValid':True,'healthy':True,
        **({'desktopUiSigner':desktop_ui_signer()}if(OPS/'desktop-ui-ed25519.pem').exists()else{}),
        **({'pastExamPreflightBindingVerified':True}if exam_expected is not None else{})}
def record(h):
 value,_=current();old=read_state('last-attempt.json')
 version_policy(h,value)
 require(version_compare(h['version'],old.get('version',value['version']))>=0,'VERSION_REGRESSION_REFUSED')
 atomic(STATE/'last-attempt.json',{'version':h['version'],'sourceSha':h['sourceSha'],'sourceRepository':SOURCE,'attemptedAt':utc(),'status':'attempt_recorded'})
 return{'status':'attempt_recorded','version':h['version'],'sourceSha':h['sourceSha']}

def transfer_helper(action,payload):
 path=OPS/'transfer.py';private(path,(0o600,0o700))
 result=decode(command(['/usr/bin/python3',str(path),action],timeout=180 if action=='prepare'else 1800,data=json.dumps(payload,separators=(',',':')).encode()))
 require(isinstance(result,dict),'TRANSFER_HELPER_RESPONSE_INVALID');return result
def transfer_payload(h,ticket):
 return{'ticket':ticket,'sourceSha':h['sourceSha'],'version':h['version'],'bytes':h['bundleBytes'],'sha256':h['bundleSha256']}
def ticket_expiry(value):
 require(isinstance(value,str),'TRANSFER_EXPIRY_INVALID')
 try:expiry=dt.datetime.fromisoformat(value.replace('Z','+00:00'))
 except Exception:raise Refused('TRANSFER_EXPIRY_INVALID')
 require(expiry.tzinfo is not None,'TRANSFER_EXPIRY_INVALID');return expiry
def registry_handler():
 import types
 path=OPS/'tencent_registry.py';private(path);private(OPS/'cnb_release.py')
 # The forced SSH command uses Python -I, which excludes the script directory.
 spec=importlib.util.spec_from_file_location('cnb_release',OPS/'cnb_release.py');contract=importlib.util.module_from_spec(spec);spec.loader.exec_module(contract);sys.modules['cnb_release']=contract
 spec=importlib.util.spec_from_file_location('tencent_registry',path);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
 return module,types.SimpleNamespace(**globals())
def prepare_transfer(h):
 ticket=uuid.uuid4().hex;result=transfer_helper('prepare',transfer_payload(h,ticket));expiry=ticket_expiry(result.get('expiresAt'));moment=dt.datetime.now(dt.timezone.utc)
 require(dt.timedelta(0)<expiry-moment<=dt.timedelta(hours=2),'TRANSFER_EXPIRY_OUT_OF_RANGE')
 require(result.get('status')=='prepared'and result.get('uploadMethod')=='PUT','TRANSFER_HELPER_RESPONSE_INVALID')
 headers=result.get('uploadHeaders');require(isinstance(headers,dict)and set(headers)=={'Content-Type','Content-Length'}and headers['Content-Type']=='application/octet-stream'and str(headers['Content-Length'])==str(h['bundleBytes']),'TRANSFER_UPLOAD_HEADERS_REFUSED')
 url=result.get('uploadUrl');require(isinstance(url,str)and len(url)<=16384,'TRANSFER_UPLOAD_URL_REFUSED');parsed=urlsplit(url)
 hosts={'teaching-production-releases-1331158445.cos.accelerate.myqcloud.com','teaching-production-releases-1331158445.cos.ap-beijing.myqcloud.com'}
 require(parsed.scheme=='https'and parsed.hostname in hosts and parsed.port in(None,443)and not parsed.username and not parsed.password and not parsed.fragment and parsed.query and parsed.path=='/teaching-production/releases/'+h['sourceSha']+'/'+ticket+'.tar','TRANSFER_UPLOAD_URL_REFUSED')
 record={'schemaVersion':1,'scope':'teaching-production','ticket':ticket,'sourceRepository':SOURCE,'sourceSha':h['sourceSha'],'version':h['version'],'bundleBytes':h['bundleBytes'],'bundleSha256':h['bundleSha256'],'createdAt':moment.isoformat(),'expiresAt':expiry.isoformat(),'used':False}
 require(not(OPS/'transfers'/(ticket+'.json')).exists(),'TRANSFER_TICKET_COLLISION')
 atomic(OPS/'transfers'/(ticket+'.json'),record)
 # The signed URL exists only in this response, not in tickets or raw logs.
 return{'status':'transfer_prepared','transferTicket':ticket,'uploadUrl':url,'expiresAt':result['expiresAt'],'uploadMethod':'PUT','uploadHeaders':headers}
def resume_transfer(h):
 bootstrap=ops.fixed_env()['PRODUCTION_ACTIVATED']=='false'
 if bootstrap:
  ready=ops.bootstrap_ready();require(version_compare(h['version'],ready['version'])>=0,'VERSION_REGRESSION_REFUSED')
  require(not h.get('allowSameVersionSourceChange'),'BOOTSTRAP_OVERRIDE_REFUSED')
 else:
  require('initialGateId'not in h,'INITIAL_GATE_ON_ACTIVE_RUNTIME_REFUSED');value,_=current();version_policy(h,value)
 previous=h['previousTransferTicket'];path=OPS/'transfers'/(previous+'.json')
 require(path.exists(),'TRANSFER_TICKET_NOT_FOUND');private(path);record=decode(path.read_bytes())
 require(record.get('schemaVersion')==1 and record.get('scope')=='teaching-production'and record.get('ticket')==previous and record.get('sourceRepository')==SOURCE,'TRANSFER_TICKET_IDENTITY_MISMATCH')
 require(all(record.get(k)==h[k]for k in('sourceSha','version'))and type(record.get('used'))is bool,'TRANSFER_TICKET_IDENTITY_MISMATCH')
 require(type(record.get('bundleBytes'))is int and 0<record['bundleBytes']<=MAX_RELAY and isinstance(record.get('bundleSha256'),str)and re.fullmatch('[0-9a-f]{64}',record['bundleSha256']),'TRANSFER_TICKET_IDENTITY_MISMATCH')
 if bootstrap:
  handler,context=initial_handler();handler.gate(context,{**h,'bundleBytes':record['bundleBytes'],'bundleSha256':record['bundleSha256']})
 else:require('initialGateId'not in record,'INITIAL_GATE_ON_ACTIVE_RUNTIME_REFUSED')
 if record.get('transport')=='registry':
  handler,context=registry_handler();return handler.prepare(context,{**h,'bundleBytes':record['bundleBytes'],'bundleSha256':record['bundleSha256']},record)
 moment=dt.datetime.now(dt.timezone.utc);created=ticket_expiry(record.get('createdAt'));expiry=ticket_expiry(record.get('expiresAt'));origin=ticket_expiry(record.get('objectCreatedAt',record.get('createdAt')))
 require(origin<=created<=moment and dt.timedelta(0)<expiry-created<=dt.timedelta(hours=2)and moment-origin<dt.timedelta(days=1),'TRANSFER_RESUME_EXPIRED')
 ticket=uuid.uuid4().hex;payload={'ticket':ticket,'previousTicket':previous,'sourceSha':h['sourceSha'],'version':h['version'],'bytes':record['bundleBytes'],'sha256':record['bundleSha256']}
 result=transfer_helper('copy',payload);completed=dt.datetime.now(dt.timezone.utc);new_expiry=ticket_expiry(result.get('expiresAt'))
 require(result.get('status')=='copied'and result.get('bytes')==record['bundleBytes']and result.get('sha256')==record['bundleSha256']and result.get('bodyHashVerified')is False,'TRANSFER_COPY_RECEIPT_MISMATCH')
 require(dt.timedelta(0)<new_expiry-completed<=dt.timedelta(hours=1),'TRANSFER_EXPIRY_OUT_OF_RANGE')
 new_expiry=min(new_expiry,completed+dt.timedelta(hours=1),origin+dt.timedelta(days=1))
 require(new_expiry>completed,'TRANSFER_RESUME_EXPIRED')
 fresh={'schemaVersion':1,'scope':'teaching-production','ticket':ticket,'sourceRepository':SOURCE,'sourceSha':h['sourceSha'],'version':h['version'],'bundleBytes':record['bundleBytes'],'bundleSha256':record['bundleSha256'],'createdAt':completed.isoformat(),'expiresAt':new_expiry.isoformat(),'objectCreatedAt':origin.isoformat(),'previousTransferTicket':previous,'used':False}
 if bootstrap:fresh['initialGateId']=h['initialGateId']
 require(not(OPS/'transfers'/(ticket+'.json')).exists(),'TRANSFER_TICKET_COLLISION');atomic(OPS/'transfers'/(ticket+'.json'),fresh)
 # Copy metadata is not a body proof: deploy still downloads and hashes it.
 return{'status':'transfer_resumed','transferTicket':ticket,'bundleBytes':record['bundleBytes'],'bundleSha256':record['bundleSha256']}
def use_transfer_ticket(h):
 ticket=h['transferTicket'];path=OPS/'transfers'/(ticket+'.json');require(path.exists(),'TRANSFER_TICKET_NOT_FOUND');private(path);record=decode(path.read_bytes())
 require(record.get('schemaVersion')==1 and record.get('scope')=='teaching-production'and record.get('ticket')==ticket and record.get('sourceRepository')==SOURCE,'TRANSFER_TICKET_IDENTITY_MISMATCH')
 require(all(record.get(k)==h[k]for k in('sourceSha','version','bundleBytes','bundleSha256')),'TRANSFER_TICKET_IDENTITY_MISMATCH')
 require(record.get('initialGateId')==h.get('initialGateId'),'INITIAL_GATE_TICKET_MISMATCH')
 require(record.get('used')is False,'TRANSFER_TICKET_ALREADY_USED')
 expiry=ticket_expiry(record.get('expiresAt'));created=ticket_expiry(record.get('createdAt'));moment=dt.datetime.now(dt.timezone.utc)
 require(created<=moment<expiry and dt.timedelta(0)<expiry-created<=dt.timedelta(hours=2),'TRANSFER_TICKET_EXPIRED')
 record['used']=True;record['usedAt']=utc();atomic(path,record)
 return transfer_payload(h,ticket)
def relay_download(h,bundle):
 payload=use_transfer_ticket(h);payload['outputPath']=str(bundle)
 result=transfer_helper('download',payload)
 require(result.get('status')=='downloaded'and result.get('bytes')==h['bundleBytes']and result.get('sha256')==h['bundleSha256'],'TRANSFER_DOWNLOAD_RECEIPT_MISMATCH')
 private(bundle);require(bundle.stat().st_size==h['bundleBytes']and hash_file(bundle)==h['bundleSha256'],'TRANSFER_DOWNLOAD_HASH_MISMATCH')
def queue_state(general):
 output=command(DOCKER+['exec','-i',general['Id'],'node','--input-type=module'],timeout=25,data=(OPS/'queue-probe.mjs').read_bytes())
 return decode(output)
def drain(general):
 deadline=time.monotonic()+900
 while True:
  value=queue_state(general)
  if value.get('idle'):return value
  require(time.monotonic()<deadline,'ACTIVE_WORK_DRAIN_TIMEOUT');time.sleep(5)
def stop_api_for_release(api):
 command(DOCKER+['stop','--time','30',api['Id']],timeout=45)
 stopped=decode(command(DOCKER+['inspect',api['Id']]))
 require(isinstance(stopped,list)and len(stopped)==1 and stopped[0]['Id']==api['Id'] and stopped[0]['Image']==api['Image']and
         stopped[0]['State'].get('Running')is False and stopped[0]['State'].get('ExitCode')==0 and
         not stopped[0]['State'].get('OOMKilled')and not stopped[0]['State'].get('Restarting'),'API_SHUTDOWN_INCOMPLETE')
def stop_workers_for_release(general,ppt):
 workers=[general,ppt]
 command(DOCKER+['stop','--time','45']+[worker['Id']for worker in workers],timeout=100)
 stopped=decode(command(DOCKER+['inspect']+[worker['Id']for worker in workers]))
 require(isinstance(stopped,list)and len(stopped)==2,'WORKER_SHUTDOWN_INCOMPLETE')
 actual={item['Id']:item for item in stopped}
 require(set(actual)=={worker['Id']for worker in workers},'WORKER_SHUTDOWN_INCOMPLETE')
 for worker in workers:
  item=actual[worker['Id']];state=item['State']
  require(item['Image']==worker['Image']and state.get('Running')is False and state.get('ExitCode')==0 and
          not state.get('OOMKilled')and not state.get('Restarting'),'WORKER_SHUTDOWN_INCOMPLETE')
def quiesce_for_rollback(before,image_proofs):
 # Postflight can fail after the new coordinator/Workers accepted work. Keep
 # their configuration in place until those writers have actually drained.
 active=ops.inspect();roles={'api':'api','worker-general':'worker','worker-ppt':'worker'}
 require(all(name in active for name in roles),'ROLLBACK_APPLICATION_SET_INCOMPLETE')
 for name,kind in roles.items():
  require(active[name]['Image']in(before[name]['Image'],image_proofs[kind]['targetId']),'ROLLBACK_APPLICATION_IMAGE_CHANGED')
 # A runner failure may happen before any business container is recreated.
 # These exact original containers were already drained before migration.
 if all(active[name]['Id']==before[name]['Id']and active[name]['State'].get('Running')is False and
        active[name]['State'].get('ExitCode')==0 and not active[name]['State'].get('OOMKilled')and
        not active[name]['State'].get('Restarting')for name in roles):return
 stop_api_guarded(active['api'])
 require(active['worker-general']['State'].get('Running')is True,'ROLLBACK_DRAIN_WORKER_UNAVAILABLE')
 drain(active['worker-general'])
 stop_workers_for_release(active['worker-general'],active['worker-ppt'])
def candidate_override(h,m,web):
 if'codex-runtime'in m['images']:
  require(all(callable(getattr(ops,name,None))for name in('codex_module','codex_context')),'CODEX_RUNTIME_ACTIVATION_NOT_INSTALLED')
 value={'services':{'api':{'image':m['images']['api']['tag']},'worker-general':{'image':m['images']['worker']['tag']},'worker-ppt':{'image':m['images']['worker']['tag']},'web':{'volumes':[{'type':'bind','source':str(web),'target':'/usr/share/nginx/html','read_only':True,'bind':{'create_host_path':True}}]}}}
 if'codex-runtime'in m['images']:
  runtime=ops.codex_module()
  require(all(callable(getattr(runtime,name,None))for name in('extension','load_settings','probe','inspect_api')),'CODEX_RUNTIME_ACTIVATION_NOT_INSTALLED')
  extra=runtime.extension(m['images']['codex-runtime']['tag'],m['runtime'],runtime.load_settings(ops))
  require(extra.get('services',{}).get('codex-agent-runtime',{}).get('logging')=={'driver':'json-file','options':{'max-size':'20m','max-file':'5'}},'CODEX_RUNTIME_LOGGING_NOT_INSTALLED')
  for name,service in extra['services'].items():value['services'].setdefault(name,{}).update(service)
  value['networks']=extra['networks']
 return value
def candidate_preflight(h,m,web):
 value=candidate_override(h,m,web);path=run_dir/'candidate-compose.release.json';atomic(path,value)
 candidate=decode(command(ops.compose_argv(include_release=False)+['-f',str(path),'config','--format','json']))
 ops.validate_release(ops.config(include_release=False),candidate)
 return value
SHUTDOWN_ACCEPTANCE_SCOPE='teaching-production-api-shutdown-v1'
SHUTDOWN_ACCEPTANCE_CHECKS=frozenset(('original_entrypoint','transport_coexistence','graceful_exit',
 'business_failure_nonzero','restart_recovery','resources_removed'))
def shutdown_acceptance_command(args):
 # Unlike a build, this process owns disposable containers and firewall rules.
 # Cancel promptly, then let its bounded finally cleanup finish before exiting.
 if client_cancelled.is_set():raise Refused(client_reason or'CLIENT_DISCONNECTED')
 process=subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
  start_new_session=True,env={'PATH':'/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                            'HOME':'/root','LANG':'C.UTF-8'})
 try:
  deadline=time.monotonic()+900
  while True:
   if client_cancelled.is_set():raise Refused(client_reason or'CLIENT_DISCONNECTED')
   remaining=deadline-time.monotonic()
   require(remaining>0,'API_SHUTDOWN_ACCEPTANCE_FAILED')
   try:stdout,stderr=process.communicate(timeout=min(1,remaining));break
   except subprocess.TimeoutExpired:continue
 except BaseException:
  try:os.killpg(process.pid,signal.SIGTERM)
  except ProcessLookupError:pass
  try:stdout,stderr=process.communicate(timeout=90)
  except subprocess.TimeoutExpired:
   try:os.killpg(process.pid,signal.SIGKILL)
   except ProcessLookupError:pass
   stdout,stderr=process.communicate(timeout=5)
  if stderr:log(stderr)
  raise
 if stderr:log(stderr)
 require(process.returncode==0,'API_SHUTDOWN_ACCEPTANCE_FAILED')
def validate_shutdown_acceptance(value,identity):
 require(isinstance(value,dict)and all(value.get(key)==expected for key,expected in identity.items())and
         type(value.get('schemaVersion'))is int and value['schemaVersion']==1 and
         value.get('status')=='passed'and value.get('executionMode')=='helper'and
         type(value.get('realModelCalls'))is int and value['realModelCalls']==0,
         'API_SHUTDOWN_ACCEPTANCE_MISMATCH')
 checks=value.get('checks')
 require(isinstance(checks,dict)and set(checks)==SHUTDOWN_ACCEPTANCE_CHECKS and
         all(checked is True for checked in checks.values()),'API_SHUTDOWN_ACCEPTANCE_INCOMPLETE')
 timings=value.get('timings')
 require(isinstance(timings,list)and len(timings)==2,'API_SHUTDOWN_ACCEPTANCE_INCOMPLETE')
 for outage,expected in ((False,0),(True,1)):
  rows=[row for row in timings if isinstance(row,dict)and row.get('databaseOutage')is outage]
  require(len(rows)==1 and type(rows[0].get('exitCode'))is int and rows[0]['exitCode']==expected and
          type(rows[0].get('seconds'))in(int,float)and 0<rows[0]['seconds']<30,
          'API_SHUTDOWN_ACCEPTANCE_INCOMPLETE')
 try:
  verified=dt.datetime.fromisoformat(value['verifiedAt'].replace('Z','+00:00'))
  require(verified.tzinfo is not None and verified<=dt.datetime.now(dt.timezone.utc)+dt.timedelta(minutes=1),
          'API_SHUTDOWN_ACCEPTANCE_MISMATCH')
 except (KeyError,TypeError,ValueError):raise Refused('API_SHUTDOWN_ACCEPTANCE_MISMATCH')
 return value
def api_shutdown_acceptance(h,m,image_proofs,before):
 """Prove this final image can stop before changing any Production service.

 The root-installed verifier creates its own labelled stack, empty stores and
 scoped copy of the actual drain helper. A helper/verifier/kernel/image change
 invalidates the cached proof; no mutable reference or signal-only proof counts.
 """
 verifier=OPS/'api_image_shutdown.py';helper=OPS/'api_drain.py'
 for path in(verifier,helper):private(path)
 reference=m['images']['api']['tag']
 image_id=image_proofs['api']['targetId']
 require(isinstance(image_id,str)and re.fullmatch('sha256:[0-9a-f]{64}',image_id),
         'API_SHUTDOWN_IMAGE_REFERENCE_REQUIRED')
 if isinstance(reference,str)and re.fullmatch(
  r'docker\.cnb\.cool/shukezhinao/edu-agent-cloud-build/api@sha256:[0-9a-f]{64}',reference):
  image_digest=reference.split('@')[1]
 else:
  # Explicit legacy original-package recovery retains its verified archive ID.
  # Never execute the legacy mutable tag even after the archive proof passes.
  require(reference=='teaching-ai-production/api:'+h['sourceSha'],'API_SHUTDOWN_IMAGE_REFERENCE_REQUIRED')
  reference=image_digest=image_id
 dependencies={name:before[name]['Image']for name in('postgres','redis')}
 require(all(isinstance(value,str)and re.fullmatch('sha256:[0-9a-f]{64}',value)
             for value in dependencies.values()),'API_SHUTDOWN_IMAGE_REFERENCE_REQUIRED')
 identity={'scope':SHUTDOWN_ACCEPTANCE_SCOPE,'sourceSha':h['sourceSha'],'version':h['version'],
  'apiImageDigest':image_digest,'apiImageId':image_id,'helperSha256':hash_file(helper),
  'scriptSha256':hash_file(verifier),'kernel':os.uname().release}
 key=hashlib.sha256(json.dumps({'identity':identity,'dependencies':dependencies},sort_keys=True,
                             separators=(',',':')).encode()).hexdigest()
 cache=STATE/'api-shutdown-acceptance';cache.mkdir(mode=0o700,exist_ok=True)
 info=cache.lstat()
 require(cache.resolve()==cache and stat.S_ISDIR(info.st_mode)and info.st_uid==0 and info.st_gid==0 and
         stat.S_IMODE(info.st_mode)==0o700,'API_SHUTDOWN_ACCEPTANCE_PATH_UNSAFE')
 receipt=cache/(key+'.json');reused=receipt.exists()or receipt.is_symlink()
 if reused:
  private(receipt);require(receipt.stat().st_size<=65536,'API_SHUTDOWN_ACCEPTANCE_MISMATCH')
  report=validate_shutdown_acceptance(decode(receipt.read_bytes()),identity)
 else:
  output=run_dir/'api-shutdown-acceptance.json'
  require(not(output.exists()or output.is_symlink()),'API_SHUTDOWN_ACCEPTANCE_PATH_UNSAFE')
  shutdown_acceptance_command(['/usr/bin/python3','-I',str(verifier),'--api-image',reference,'--source-sha',h['sourceSha'],
    '--version',h['version'],'--helper-source',str(helper),'--mode','helper','--output',str(output),
    '--postgres-image',dependencies['postgres'],'--redis-image',dependencies['redis']])
  private(output);require(output.stat().st_size<=65536,'API_SHUTDOWN_ACCEPTANCE_MISMATCH')
  report=validate_shutdown_acceptance(decode(output.read_bytes()),identity)
  require(hash_file(helper)==identity['helperSha256']and hash_file(verifier)==identity['scriptSha256'],
          'API_SHUTDOWN_ACCEPTANCE_MISMATCH')
 # A synthetic acceptance must never replace, stop or reconfigure a live service.
 after=ops.inspect()
 require(set(after)==set(before)and all(after[name]['Id']==item['Id']and after[name]['Image']==item['Image']and
         after[name]['State']['StartedAt']==item['State']['StartedAt']for name,item in before.items()),
         'API_SHUTDOWN_ACCEPTANCE_PRODUCTION_CHANGED')
 require(ops.snapshot().get('healthy')is True,'TARGET_UNHEALTHY')
 if not reused:atomic(receipt,report)
 return{'scope':SHUTDOWN_ACCEPTANCE_SCOPE,'apiImageDigest':identity['apiImageDigest'],
  'helperSha256':identity['helperSha256'],'scriptSha256':identity['scriptSha256'],
  'receiptSha256':hash_file(receipt),'verifiedAt':report['verifiedAt'],'cached':reused}
def remove_obsolete_runtime():
 ids=command(DOCKER+['ps','-aq','--filter','label=com.docker.compose.project='+PROJECT,'--filter','label=com.docker.compose.service=codex-agent-runtime']).decode().split()
 require(len(ids)<=1 and all(re.fullmatch('[0-9a-f]{12,64}',x)for x in ids),'CODEX_ORPHAN_SCOPE_REFUSED')
 if not ids:return
 containers=decode(command(DOCKER+['inspect',*ids]))
 require(len(containers)==len(ids),'CODEX_ORPHAN_SCOPE_REFUSED')
 for identity,container in zip(ids,containers):
  labels=container['Config'].get('Labels',{})
  require(container['Id'].startswith(identity)and labels.get('com.docker.compose.project')==PROJECT and labels.get('com.docker.compose.service')=='codex-agent-runtime'and labels.get('com.docker.compose.oneoff')=='False'and container['Config'].get('User')=='1000:1000'and all(m.get('Type')=='tmpfs'and m.get('Destination')=='/tmp'for m in container.get('Mounts',[])),'CODEX_ORPHAN_SCOPE_REFUSED')
 command(DOCKER+['rm','--force',*ids],timeout=30)
def up_four():
 configured=ops.preflight()
 runtime='codex-agent-runtime'in configured['services']
 if runtime:command(ops.compose_argv()+['up','-d','--no-deps','--no-build','--pull','never','--force-recreate','--wait','--wait-timeout','90','codex-agent-runtime'],timeout=120)
 command(ops.compose_argv()+['up','-d','--no-deps','--no-build','--pull','never','--force-recreate','--wait','--wait-timeout','180','api','worker-general','worker-ppt','web'],timeout=300)
 if not runtime:remove_obsolete_runtime()
def verify_restored(value,before,recreated):
 deadline=time.monotonic()+180
 while True:
  sample=ops.snapshot()
  if sample['healthy']:break
  require(time.monotonic()<deadline,'ROLLBACK_HEALTH_NOT_RESTORED');time.sleep(4)
 restored,after=current();require(restored==value and set(after)==set(before),'ROLLBACK_IDENTITY_NOT_RESTORED')
 for name in before:
  require(after[name]['Image']==before[name]['Image'],'ROLLBACK_IMAGE_NOT_RESTORED')
  if not recreated or name in('gateway','postgres','redis','storage'):
   require(after[name]['Id']==before[name]['Id'],'ROLLBACK_CONTAINER_NOT_RESTORED')
  if name in('gateway','postgres','redis','storage'):
   require(after[name]['State']['StartedAt']==before[name]['State']['StartedAt'],'IMMUTABLE_SERVICE_CHANGED')
def migration(h,m):
 env=ops.config()['services']['api']['environment'];ops.isolation(env,'api')
 require('\n'not in env['DATABASE_URL']and'\r'not in env['DATABASE_URL'],'MIGRATION_DATABASE_URL_INVALID')
 filename=run_dir/'migration.env';atomic(filename,('DATABASE_URL='+env['DATABASE_URL']+'\nNODE_ENV=production\nPRISMA_MIGRATE_DEPLOY=false\nPRISMA_DB_PUSH=false\n').encode())
 name=PROJECT+'-migrate-'+h['sourceSha'][:12]+'-'+uuid.uuid4().hex[:8]
 try:command(DOCKER+['run','--rm','--name',name,'--network',PROJECT+'_app','--env-file',str(filename),'--entrypoint','/usr/local/bin/node',m['images']['api']['tag'],'/app/node_modules/prisma/build/index.js','migrate','deploy','--schema','/app/prisma/schema.prisma'],timeout=600)
 finally:
  filename.unlink(missing_ok=True)
  subprocess.run(DOCKER+['rm','--force',name],capture_output=True,timeout=30,env=ops.fixed_env())
def postflight(h,m,before,image_proofs):
 deadline=time.monotonic()+180
 while True:
  sample=ops.snapshot()
  if sample['healthy']:break
  require(time.monotonic()<deadline,'RELEASE_HEALTH_TIMEOUT');time.sleep(4)
 value,after=current();require(value['version']==h['version']and value['buildSha']==h['sourceSha'],'RUNNING_WEB_VERSION_MISMATCH')
 for name,kind in [('api','api'),('worker-general','worker'),('worker-ppt','worker')]:require(after[name]['Image']==image_proofs[kind]['targetId'],'RUNNING_IMAGE_ID_MISMATCH')
 runtime_health=None
 if'codex-runtime'in m['images']:
  require(after['codex-agent-runtime']['Image']==image_proofs['codex-runtime']['targetId'],'RUNNING_CODEX_IMAGE_ID_MISMATCH')
  runtime_health=ops.codex_module().probe(ops.codex_context(),after['api']['Id'],m['runtime'])
 for name in('gateway','postgres','redis','storage'):require(after[name]['Id']==before[name]['Id']and after[name]['State']['StartedAt']==before[name]['State']['StartedAt'],'IMMUTABLE_SERVICE_CHANGED')
 response=decode(command(['/usr/bin/curl','--silent','--show-error','--fail','--max-time','10','http://127.0.0.1:28080/version.json'],timeout=15));require(response.get('version')==h['version']and response.get('buildSha')==h['sourceSha'],'PUBLIC_WEB_VERSION_MISMATCH')
 return{'healthy':True,'version':h['version'],'sourceSha':h['sourceSha'],'workerConsumers':[x['workers']for x in sample['dependencies']['consumers']],'images':image_proofs,'immutableServicesPreserved':4,'modelsInvokedByReceiver':0,**({'codex':runtime_health}if runtime_health else{})}
def deploy(h,stream):
 global run_dir,phase,rolling_back,maintenance_started
 require_host_ready()
 require(not(STATE/'codex-configuration.pending.json').exists(),'CODEX_CONFIGURATION_RECOVERY_REQUIRED')
 observed=release_status(h)
 if observed['state']=='deployed':
  return{key:value for key,value in dict(observed,status='deployed',alreadyDeployed=True).items()if key not in('state','recoveryRequired')}
 require(observed['recoveryRequired']is False,'RELEASE_OPERATION_RECOVERY_REQUIRED')
 if ops.fixed_env()['PRODUCTION_ACTIVATED']=='false':
  handler,context=initial_handler();return handler.deploy(context,h,stream)
 require('initialGateId'not in h,'INITIAL_GATE_ON_ACTIVE_RUNTIME_REFUSED')
 value,before=current();version_policy(h,value)
 timing_start();release_phase('release-preflight')
 staging=OPS/'incoming';staging.mkdir(mode=0o700,exist_ok=True);run_dir=staging/(h['sourceSha']+'-'+uuid.uuid4().hex[:12]);run_dir.mkdir(mode=0o700)
 require_release_disk(h['bundleBytes'])
 handler,context=registry_handler();registry=handler.ticket(context,h)
 if registry:
  release_phase('registry-pull');m,web,web_info,image_proofs=handler.pull(context,h,stream,registry)
 else:
  release_phase('receive');bundle=run_dir/'bundle.tar'
  if'transferTicket'in h:
   start_liveness(stream);release_phase('relay-download');relay_download(h,bundle)
  else:
   receive(stream,bundle,h['bundleBytes'],h['bundleSha256'],require_eof=False);start_liveness(stream)
  unpack_bundle(bundle,run_dir);m=manifest(run_dir/'manifest.json',h)
  release_phase('validate-artifacts');web=run_dir/'web-dist';web_info=web_unpack(run_dir/'web.tar.gz',web,h);expanded,archive_configs=images_unpack(run_dir/'images.tar.zst',m,h)
  release_phase('load-images');existing_policies={}
  for item in m['images'].values():
   existing=subprocess.run(DOCKER+['image','inspect',item['tag']],capture_output=True,timeout=30,env=ops.fixed_env())
   if existing.returncode==0:existing_policies[item['tag']]=existing_image_policy(decode(existing.stdout)[0],archive_configs[item['tag']],item,h,before)
  command(DOCKER+['load','--input',str(expanded)],timeout=900)
  image_proofs={}
  for kind,item in m['images'].items():
   image=decode(command(DOCKER+['image','inspect',item['tag']]))[0];image_proofs[kind]={**image_equivalence(image,archive_configs[item['tag']],item,h),**existing_policies.get(item['tag'],{'inactiveTagRebound':False})}
 # Daily recovery is owned by the Mac operator; releases do not capture or upload backups.
 snapshot_id=None
 target=artifact_directory(h)
 if target.exists():
  require(target.resolve()==target and target.is_dir()and(target/'manifest.json').read_bytes()==(run_dir/'manifest.json').read_bytes(),'RELEASE_DIRECTORY_COLLISION')
  web_permissions(target/'web-dist')
  require(desktop_ui_candidate(target/'web-dist',h)==desktop_ui_candidate(web,h),'UI_REUSE_MISMATCH')
  shutil.rmtree(web)
 else:
  target.mkdir(mode=0o700);shutil.move(str(web),target/'web-dist');atomic(target/'manifest.json',(run_dir/'manifest.json').read_bytes())
 ui_request=desktop_ui_candidate(target/'web-dist',h)
 release_phase('candidate-preflight');candidate=candidate_preflight(h,m,target/'web-dist')
 exam_binding=prepare_exam_binding(value,before,h,m,image_proofs)
 release_phase('api-shutdown-acceptance');shutdown_proof=api_shutdown_acceptance(h,m,image_proofs,before)
 previous=OVERRIDE.read_bytes()if OVERRIDE.exists()else None
 atomic(run_dir/'rollback-metadata.json',{'previousOverridePresent':previous is not None,'previousSourceSha':value['buildSha'],'snapshotId':snapshot_id})
 if exam_binding is not None:
  atomic(run_dir/'past-exam-preflight-binding.json',{'previous':exam_binding[0],'candidate':exam_binding[1]})
  sync_directory(run_dir)
 if previous is not None:atomic(run_dir/'previous-compose.release.yaml',previous)
 stopped=False;switched=False;migration_started=False;migration_ok=False
 with admission_scope(h) as admission, ops.maintenance('ci-release-'+h['sourceSha'][:12],minutes=45):
  maintenance_started=time.perf_counter()
  operation=release_operation_create(h,value,before)
  forced=None;forced_requested=False;force_intent=False
  try:
   if admission is not None:
    release_phase('gate-critical');admission_request(admission,'enter_critical',requireStorageWriteBarrier=False)
   release_phase('drain')
   force_path=STATE/'api-force-stop-once.json';force_intent=force_path.exists()or force_path.is_symlink()
   forced=claim_force_resume(h,value,before['api'],registry)
   if forced is not None:drain(before['worker-general'])
   operation=release_operation_phase(operation,'api_stop_requested')
   def mark_stopped():
    nonlocal stopped
    stopped=True
   def verify_forced_queue():
    if forced is not None:require(queue_state(before['worker-general']).get('idle') is True,'FORCE_RESUME_ACTIVE_WORK')
   def mark_request():
    nonlocal forced_requested
    if forced is not None:forced_requested=True
   stop_api_guarded(before['api'],mark_stopped,forced['expiresAt'] if forced else None,verify_forced_queue,mark_request)
   operation=release_operation_phase(operation,'api_stopped')
   release_phase('worker-drain')
   drain(before['worker-general'])
   release_phase('worker-stop')
   operation=release_operation_phase(operation,'worker_stop_requested')
   stop_workers_for_release(before['worker-general'],before['worker-ppt'])
   operation=release_operation_phase(operation,'workers_stopped')
   release_phase('migration');operation=release_operation_phase(operation,'migration_started');migration_started=True
   if admission is not None:admission['migrationStarted']=True
   migration(h,m);migration_ok=True
   release_phase('activate');operation=release_operation_phase(operation,'activation_started');switched=True;atomic(OVERRIDE,candidate);ops.preflight();up_four()
   release_phase('verify');operation=release_operation_phase(operation,'verification_started');verification=postflight(h,m,before,image_proofs)
   if exam_binding is not None:
    bind_exam_to_live(exam_binding[1],exam_binding[0]);verification['pastExamPreflightBindingVerified']=True
   verification['apiShutdownAcceptance']=shutdown_proof
   if ui_request is not None:
    verification['desktopUiManifestHash']=publish_desktop_ui(target/'web-dist',ui_request)
    verification['desktopUiSha256']=decode(ui_request)['sha256']
   admission_release(admission)
   finish_liveness()
   result={'status':'deployed','version':h['version'],'sourceSha':h['sourceSha'],'bundleBytes':h['bundleBytes'],'bundleSha256':h['bundleSha256'],'snapshotId':snapshot_id,'backupPolicy':'mac-direct-daily-no-pre-release-backup','verification':verification,'deployedAt':utc(),'sourceRepository':SOURCE,'apiShutdown':{'mode':'forced','approval':'claimed','requestAttempted':forced_requested,'stopConfirmed':stopped,'outcome':'confirmed','exitCode':137,'approvalId':forced['nonce']} if forced else {'mode':'graceful','exitCode':0}}
   attach_timings(result)
   atomic(STATE/'last-success.json',result);atomic(target/'deployment-receipt.json',result);release_operation_clear(operation)
  except Exception as error:
   rolling_back=True
   phase_before_rollback=phase;release_phase('rollback');rollback_ok=True;rollback_cause=None
   try:
    if phase_before_rollback in('worker-stop','migration','activate')or isinstance(error,Refused)and str(error)in('API_DRAIN_STOP_UNCERTAIN','API_DRAIN_CLEANUP_FAILED','API_DRAIN_RECOVERY_REQUIRED'):
     raise Refused('API_DRAIN_MANUAL_RECOVERY_REQUIRED')
    operation=release_operation_phase(operation,'rollback_started')
    if switched:
     quiesce_for_rollback(before,image_proofs)
     if previous is None:OVERRIDE.unlink(missing_ok=True)
     else:atomic(OVERRIDE,previous)
     up_four()
    elif stopped:command(DOCKER+['start',before['api']['Id'],before['worker-general']['Id'],before['worker-ppt']['Id']],timeout=60)
    if stopped:verify_restored(value,before,recreated=switched)
    else:require(ops.snapshot().get('healthy')is True,'ROLLBACK_HEALTH_NOT_RESTORED')
    if exam_binding is not None:bind_exam_to_live(exam_binding[0],exam_binding[1])
   except Exception as rollback_error:rollback_ok=False;rollback_cause=str(rollback_error)if isinstance(rollback_error,Refused)else type(rollback_error).__name__
   result={'status':'failed','code':'DEPLOY_FAILED_ROLLBACK_RESTORED'if rollback_ok else'DEPLOY_FAILED_ROLLBACK_INCOMPLETE','causeCode':str(error)if isinstance(error,Refused)else type(error).__name__,'rollbackCauseCode':rollback_cause,'phase':phase_before_rollback,'version':h['version'],'sourceSha':h['sourceSha'],'bundleBytes':h['bundleBytes'],'bundleSha256':h['bundleSha256'],'snapshotId':snapshot_id,'configurationRollbackSucceeded':rollback_ok,'databaseAutomaticallyRestored':False,'migrationStarted':migration_started,'migrationSucceeded':migration_ok,'manualDatabaseReviewRequired':migration_started,'failedAt':utc()}
   if force_intent:
    result['apiShutdown']={'mode':'forced','approval':'claimed' if forced else 'claim_not_confirmed',
     'requestAttempted':forced_requested,'stopConfirmed':stopped,
     'outcome':'confirmed' if stopped else 'unknown' if forced_requested else 'not_requested',
     **({'approvalId':forced['nonce']} if forced else {})}
   attach_timings(result)
   record_failed_operation(operation,result,target,run_dir);return result
 return result
def stage(h,stream):
 global run_dir,phase
 timing_start();release_phase('release-preflight')
 require_host_ready()
 require(not(STATE/'codex-configuration.pending.json').exists(),'CODEX_CONFIGURATION_RECOVERY_REQUIRED')
 require('transferTicket'in h,'STAGE_RELAY_REQUIRED')
 if ops.fixed_env()['PRODUCTION_ACTIVATED']=='false':
  ready=ops.bootstrap_ready();require(version_compare(h['version'],ready['version'])>=0,'VERSION_REGRESSION_REFUSED');require(not h.get('allowSameVersionSourceChange'),'BOOTSTRAP_OVERRIDE_REFUSED')
  before=ops.bootstrap_containers()
 else:
  value,before=current();version_policy(h,value)
 staging=OPS/'incoming';staging.mkdir(mode=0o700,exist_ok=True);run_dir=staging/(h['sourceSha']+'-'+uuid.uuid4().hex[:12]);run_dir.mkdir(mode=0o700)
 require_release_disk(h['bundleBytes'])
 handler,context=registry_handler();registry=handler.ticket(context,h)
 if registry:
  release_phase('stage-registry-pull');m,web,web_info,proofs=handler.pull(context,h,stream,registry)
 else:
  release_phase('stage-relay-download');start_liveness(stream);bundle=run_dir/'bundle.tar';relay_download(h,bundle)
  release_phase('stage-validate');unpack_bundle(bundle,run_dir);m=manifest(run_dir/'manifest.json',h);web=run_dir/'web-dist';web_info=web_unpack(run_dir/'web.tar.gz',web,h);expanded,configs=images_unpack(run_dir/'images.tar.zst',m,h)
  release_phase('stage-load-images')
  for item in m['images'].values():
   existing=subprocess.run(DOCKER+['image','inspect',item['tag']],capture_output=True,timeout=30,env=ops.fixed_env())
   if existing.returncode==0:existing_image_policy(decode(existing.stdout)[0],configs[item['tag']],item,h,before)
  command(DOCKER+['load','--input',str(expanded)],timeout=900);proofs={}
  for kind,item in m['images'].items():proofs[kind]=image_equivalence(decode(command(DOCKER+['image','inspect',item['tag']]))[0],configs[item['tag']],item,h)
 target=artifact_directory(h)
 if target.exists():
  require(target.resolve()==target and target.is_dir()and(target/'manifest.json').read_bytes()==(run_dir/'manifest.json').read_bytes(),'RELEASE_DIRECTORY_COLLISION');web_permissions(target/'web-dist')
  require(desktop_ui_candidate(target/'web-dist',h)==desktop_ui_candidate(web,h),'UI_REUSE_MISMATCH')
  shutil.rmtree(web)
 else:
  target.mkdir(mode=0o700);shutil.move(str(web),target/'web-dist');atomic(target/'manifest.json',(run_dir/'manifest.json').read_bytes())
 result={'status':'staged','sourceSha':h['sourceSha'],'version':h['version'],'transferTicket':h['transferTicket'],'bundleBytes':h['bundleBytes'],'bundleSha256':h['bundleSha256']}
 if(run_dir/'registry-timings.json').exists():result['timings']=decode((run_dir/'registry-timings.json').read_bytes())
 attach_timings(result)
 atomic(target/'stage-receipt.json',{**result,'images':proofs,'web':web_info,'stagedAt':utc(),'appDeployments':0,'databaseMigrations':0,'servicesModified':0});finish_liveness();return result
def diagnostics(h,stream):
 destination=OPS/'diagnostics'/h['sourceSha'];destination.mkdir(mode=0o700,parents=True,exist_ok=True)
 require(destination.resolve()==destination and destination.stat().st_uid==0,'DIAGNOSTICS_PATH_UNSAFE')
 name=(h.get('runId')or dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ'))+'.log';temp=destination/(name+'.tmp-'+uuid.uuid4().hex)
 try:
  receive(stream,temp,h['bundleBytes'],h['bundleSha256']);target=destination/name
  require(not target.exists()and not target.is_symlink(),'DIAGNOSTICS_ALREADY_EXISTS');os.replace(temp,target)
 finally:temp.unlink(missing_ok=True)
 return{'status':'diagnostics_saved','bytes':h['bundleBytes'],'sha256':h['bundleSha256']}
def main():
 global phase
 require(len(sys.argv)==1,'ARGUMENTS_REFUSED');stream=os.fdopen(os.dup(sys.stdin.fileno()),'rb',buffering=0)
 try:
  signal.alarm(45);h=header(stream);initialize(h['action']);signal.alarm(10800 if h['action']in('deploy','stage')else 1830 if h['action']=='resume-transfer'else 180 if h['action']=='prepare-transfer'else 120 if h['action']=='diagnostics'else 45)
  if h['action']=='diagnostics':return diagnostics(h,stream)
  if h['action']=='verify':require(stream.read(1)==b'','PAYLOAD_UNEXPECTED');return verify(h)
  if h['action']=='capacity':require(stream.read(1)==b'','PAYLOAD_UNEXPECTED');return dict(capacity_report(),status='capacity')
  if h['action']=='build-preflight':
   require(stream.read(1)==b'','PAYLOAD_UNEXPECTED')
   with release_lock():return build_preflight(h)
  if h['action']=='release-status':require(stream.read(1)==b'','PAYLOAD_UNEXPECTED');return release_status(h)
  if h['action']=='prepare-registry':
   require(stream.read(1)==b'','PAYLOAD_UNEXPECTED');handler,context=registry_handler();return handler.prepare(context,h)
  if h['action']=='prepare-transfer':require(stream.read(1)==b'','PAYLOAD_UNEXPECTED');return prepare_transfer(h)
  if h['action']=='resume-transfer':
   require(stream.read(1)==b'','PAYLOAD_UNEXPECTED')
   with release_lock():return resume_transfer(h)
  if h['action']=='record-attempt':
   require(stream.read(1)==b'','PAYLOAD_UNEXPECTED')
   with release_lock():return record(h)
  if h['action']=='stage':
   with release_lock():return stage(h,stream)
  with release_lock():return deploy(h,stream)
 finally:finish_liveness();stream.close()
def alarm(_signum,_frame):raise Refused('RECEIVER_DEADLINE_EXCEEDED')
signal.signal(signal.SIGALRM,alarm)
def interrupted(_signum,_frame):raise Refused('RECEIVER_INTERRUPTED')
for _signal in(signal.SIGTERM,signal.SIGINT,signal.SIGHUP):signal.signal(_signal,interrupted)
def client_interrupt(_signum,_frame):raise Refused(client_reason or'CLIENT_DISCONNECTED')
signal.signal(signal.SIGUSR1,client_interrupt)
if __name__=='__main__':
 try:
  result=main();print(json.dumps(result,separators=(',',':')));sys.exit(1 if result.get('status')=='failed'else 0)
 except Exception as error:
  if run_dir:log(('receiver failure phase='+phase+' code='+(str(error)if isinstance(error,Refused)else type(error).__name__)+'\n').encode())
  print(json.dumps({'status':'failed','code':str(error)if isinstance(error,Refused)else'RECEIVER_FAILED','phase':phase},separators=(',',':')));sys.exit(1)
 finally:
  if run_dir and run_dir.parent==OPS/'incoming'and run_dir.resolve()==run_dir:
   for name in('bundle.tar','bundle.tar.cos-partial','images.tar','images.tar.zst','web.tar.gz'):(run_dir/name).unlink(missing_ok=True)
   if(run_dir/'web-dist').is_dir():shutil.rmtree(run_dir/'web-dist')
