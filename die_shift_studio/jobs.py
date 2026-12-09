"""Installation-local projects with atomic saves and safe job names."""
import json,os,re,sys,tempfile
from pathlib import Path

REALDATA_DIRECTORY = 'RealDataAnalyse'
PROJECT_DIRECTORIES = (
    'Cache', 'Cache/runtime',
    *(f'{REALDATA_DIRECTORY}/{name}' for name in (
        'Excel', 'Template', 'Output', 'Tasks/Plans', 'logs',
        'Cache/Batches', 'Cache/History', 'Cache/Imports', 'Cache/Inputs',
        'Cache/Locks', 'Cache/Manual', 'Cache/Plans',
    )),
)


def provision_project(folder):
    """Create the fixed project directories without moving any existing files."""
    root = Path(folder).resolve()
    paths = [root / name for name in PROJECT_DIRECTORIES]
    for path in paths:
        if path.resolve() != path:
            raise ValueError(f'文件必须位于所选项目文件夹内，固定目录不可重定向：{path}')
    for path in paths:
        path.mkdir(parents=True, exist_ok=True)
    return root / REALDATA_DIRECTORY


def measured_workspace(project):
    """Find a project's RealDataAnalyse workspace, including plan snapshots."""
    folder = Path(project).resolve().parent
    workspace, cache, plans = folder.parent.parent.parent, folder.parent.parent, folder.parent
    if (workspace.name, cache.name, plans.name) == (REALDATA_DIRECTORY, 'Cache', 'Plans'):
        return workspace
    workspace = folder / REALDATA_DIRECTORY
    return workspace if workspace.is_dir() and workspace.resolve() == workspace else folder


def installation_root():
    return Path(sys.executable).resolve().parent if getattr(sys,'frozen',False) else Path(__file__).resolve().parent.parent

def job_path(directory,name):
    name=name.strip()
    if not name or len(name)>80 or name in ('.','..') or re.search(r'[\\/:*?"<>|\x00-\x1f]',name) or name.endswith(('.', ' ')):
        raise ValueError('工程名称须为1～80个字符，不能包含路径分隔符或文件名禁用字符')
    if name.split('.')[0].upper() in {'CON','PRN','AUX','NUL',*[f'COM{i}' for i in range(1,10)],*[f'LPT{i}' for i in range(1,10)]}:
        raise ValueError('该名称属于系统保留名称，请换一个名称')
    return Path(directory).resolve()/name/(name+'.dshift.json')

def list_jobs(directory):
    folder=Path(directory);folder.mkdir(parents=True,exist_ok=True);out=[]
    for path in sorted([*folder.glob('*.json'),*folder.glob('*/*.json')],key=lambda p:p.name.casefold()):
        try:
            data=json.loads(path.read_bytes())
            if isinstance(data,dict) and 'gds_path' in data and 'parameters' in data:
                out.append((path.name.removesuffix('.json').removesuffix('.dshift'),path.resolve()))
        except (OSError,ValueError):continue
    chosen={}
    for name,path in out:
        if name not in chosen or path.parent!=folder.resolve():chosen[name]=path
    return sorted(chosen.items(),key=lambda q:q[0].casefold())

def atomic_save(path,project):
    path=Path(path).resolve();path.parent.mkdir(parents=True,exist_ok=True);temp=None
    try:
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=path.parent,prefix='.'+path.name+'.',suffix='.tmp',delete=False) as f:
            temp=Path(f.name);json.dump(project,f,ensure_ascii=False,indent=2);f.flush();os.fsync(f.fileno())
        os.replace(temp,path)
    finally:
        if temp is not None and temp.exists():temp.unlink()


def local_source(project,source):
    """Copy an immutable input into the project, never overwrite different copper."""
    import hashlib,shutil
    project=Path(project).resolve();source=Path(source).resolve();project.parent.mkdir(parents=True,exist_ok=True)
    if source.parent==project.parent:return source.name
    digest=hashlib.sha256(source.read_bytes()).hexdigest()
    target=project.parent/source.name
    if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest()!=digest:
        target=project.parent/(source.stem+'-'+digest[:16]+source.suffix)
    if not target.exists():
        fd,name=tempfile.mkstemp(dir=project.parent,prefix='.source-');os.close(fd)
        try:
            shutil.copyfile(source,name)
            with open(name,'rb+') as f:os.fsync(f.fileno())
            os.replace(name,target)
        finally:
            if os.path.exists(name):os.unlink(name)
    return target.name


def resolve_project_path(path):
    path=Path(path).expanduser().resolve()
    if path.is_dir():
        candidates=[]
        for candidate in path.glob('*.json'):
            try:value=json.loads(candidate.read_bytes())
            except (ValueError,OSError):continue
            if isinstance(value,dict) and 'gds_path' in value and 'parameters' in value:candidates.append(candidate)
        if len(candidates)!=1:raise ValueError('项目文件夹须包含唯一工程JSON')
        return candidates[0]
    return path


def stored_path(value):
    """Interpret portable separators and keep foreign Windows roots distinguishable."""
    from pathlib import PureWindowsPath

    raw = str(value)
    windows = PureWindowsPath(raw)
    if '\\' in raw or windows.drive:
        return Path(raw) if os.name == 'nt' else Path(raw.replace('\\', '/'))
    return Path(raw).expanduser()


def project_drawing(project, raw, digest=None, *, root=None, allow_external=True):
    """Find the original drawing by project-relative path, name or saved SHA-256."""
    from pathlib import PureWindowsPath
    import hashlib

    folder = Path(project).resolve().parent
    root = Path(root).resolve() if root else folder
    hint = stored_path(raw)
    foreign = os.name != 'nt' and bool(PureWindowsPath(str(raw)).drive)
    source = None if foreign else (hint if hint.is_absolute() else folder / hint).resolve()
    if source and source.is_relative_to(root) and source.is_file():
        return source

    extensions = {'.gds', '.oas', '.oasis', '.dxf'}
    ignored = {'cache', 'output', 'tasks', 'logs', 'excel', 'template', 'realdataanalyse'}
    candidates = []
    for directory, children, files in os.walk(root):
        children[:] = [name for name in children if name.casefold() not in ignored and not name.startswith('.')]
        for name in files:
            if name.casefold() != hint.name.casefold() and (not digest or Path(name).suffix.lower() not in extensions):
                continue
            candidate = (Path(directory) / name).resolve()
            if candidate.is_relative_to(root) and candidate.is_file() and candidate not in candidates:
                candidates.append(candidate)
    matching_name = [path for path in candidates if path.name.casefold() == hint.name.casefold()]
    if digest:
        matching_hash = []
        for candidate in matching_name or candidates:
            with candidate.open('rb') as stream:
                check = hashlib.sha256()
                while chunk := stream.read(1024**2):
                    check.update(chunk)
            if check.hexdigest() == digest:
                matching_hash.append(candidate)
        if len(matching_hash) == 1:
            return matching_hash[0]
        if len(matching_hash) > 1:
            matching_name = matching_hash
    if source and allow_external and source.is_file():
        return source
    if len(matching_name) == 1 and not digest:
        return matching_name[0]
    if len(matching_name) == 1:
        raise ValueError(f'重定位候选图纸与工程 SHA-256 不一致：{matching_name[0]}')
    if matching_name:
        raise ValueError(f'找到多份候选图纸：{hint.name}。请在工程中明确指定源文件')
    raise FileNotFoundError(f'项目图纸不存在：{hint.name}（{root}）')
