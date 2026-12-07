"""Generate the PE version resource for the Windows bundle."""

import re
import sys
from pathlib import Path


version = sys.argv[1]
if not re.fullmatch(r'\d+\.\d+\.\d+', version):
    raise SystemExit('Expected X.Y.Z')
numbers = (*map(int, version.split('.')), 0)
resource = f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={numbers}, prodvers={numbers}, mask=63, flags=0,
    OS=0x40004, fileType=1, subtype=0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904b0', [
      StringStruct('FileDescription', 'Bonit Report Intake'),
      StringStruct('FileVersion', '{version}'),
      StringStruct('InternalName', 'Bonit'),
      StringStruct('OriginalFilename', 'Bonit.exe'),
      StringStruct('ProductName', 'Bonit Report Intake'),
      StringStruct('ProductVersion', '{version}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""
Path(sys.argv[2]).write_text(resource, encoding='utf-8')
