# -*- mode: python ; coding: utf-8 -*-
import dis
import sys

# Work around CPython 3.10.0 dis._unpack_opargs (bpo-45757) crashing on rich.color.
if sys.version_info[:3] == (3, 10, 0):
    def _fixed_unpack_opargs(code):
        extended_arg = 0
        for i in range(0, len(code), 2):
            op = code[i]
            if op >= dis.HAVE_ARGUMENT:
                arg = code[i + 1] | extended_arg
                extended_arg = (arg << 8) if op == dis.EXTENDED_ARG else 0
            else:
                arg = None
                extended_arg = 0
            yield (i, op, arg)
    dis._unpack_opargs = _fixed_unpack_opargs

from pathlib import PurePath
from PyInstaller.utils.hooks import collect_data_files, copy_metadata

# Transformers discovers lazy exports by inspecting its source tree. Include
# module sources, but leave training frameworks and GPU libraries out.
datas = [
    ('VERSION', '.'),
    ('assets/proteus.ico', 'assets'),
    ('assets/Apache-2.0.txt', 'models/all-MiniLM-L12-v2'),
    ('frontend/dist', 'frontend/dist'),
    ('backend/fixtures/demo_sent_emails.json', 'backend/fixtures'),
    ('mcp_server/SKILL.md', 'mcp_server'),
    ('build/all-MiniLM-L12-v2', 'models/all-MiniLM-L12-v2'),
]
datas += collect_data_files('kernels')
datas += collect_data_files('transformers', include_py_files=True)
datas += collect_data_files('sentence_transformers', include_py_files=True)
for package in ('torch', 'sentence-transformers', 'transformers', 'lancedb', 'mcp', 'scikit-learn'):
    datas += copy_metadata(package)

a = Analysis(
    ['launcher.py'],
    datas=datas,
    hiddenimports=[
        'backend.main', 'mcp_server.proteus_mcp', 'uvicorn', 'fastapi',
        'cryptography', 'lancedb', 'sentence_transformers',
        'transformers.models.auto.modeling_auto', 'transformers.models.bert.modeling_bert',
        'transformers.models.bert.tokenization_bert', 'transformers.models.auto.tokenization_auto',
        'sklearn.metrics.pairwise', 'scipy.spatial.distance',
    ],
    excludes=[
        'tests', 'eval', 'local_user_data', 'pytest', 'IPython', 'tkinter',
        'torchvision', 'torchaudio', 'torchao', 'bitsandbytes', 'triton',
        'datasets', 'trl', 'peft', 'accelerate', 'tensorboard', 'matplotlib',
    ],
)

def include_file(entry):
    path = PurePath(entry[0].lower())
    if set(path.parts) & {'__pycache__', 'tests', 'eval', 'local_user_data'}:
        return False
    # The transformers hook collects metadata even for excluded training
    # libraries. Its presence makes sentence-transformers try to import them.
    if path.parts[0].endswith('.dist-info') and path.parts[0].split('-')[0] in {
        'datasets', 'peft', 'accelerate', 'bitsandbytes', 'trl', 'triton',
        'torchvision', 'torchaudio', 'torchao',
    }:
        return False
    return not (path.suffix == '.dll' and path.name.startswith(
        ('cuda', 'cudnn', 'cublas', 'cufft', 'curand', 'cusolver', 'cusparse',
         'nvrtc', 'nvjitlink', 'torch_cuda', 'c10_cuda')))

a.datas = list(filter(include_file, a.datas))
a.binaries = list(filter(include_file, a.binaries))
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True, name='Proteus',
    console=True, upx=False, icon='assets/proteus.ico', version='assets/version_info.txt',
)
coll = COLLECT(exe, a.binaries, a.datas, name='Proteus', upx=False)
