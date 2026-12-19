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

a = Analysis(
    ['launcher.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('mcp_server/SKILL.md', 'mcp_server'),
    ],
    hiddenimports=[
        'mcp',
        'mcp.server.fastmcp',
        'mcp.server.mcpserver',
        'httpx',
        'anyio',
        'mcp_server',
        'mcp_server.proteus_mcp',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='Proteus',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version='assets/version_info.txt',
    icon=['assets/proteus.ico'],
)
