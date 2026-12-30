"""Select the matching registered 04.04 Scanmatik architecture on Windows."""
import subprocess,sys,os
from pathlib import Path
from sm3 import adapter,BITS
from logger import main
if __name__=='__main__':
    os.chdir(Path(__file__).resolve().parent)
    if sys.platform=='win32' and '--demo' not in sys.argv:
        try:adapter()
        except RuntimeError as err:
            other=96-BITS
            if 'bit' in str(err):
                try:
                    cmd=['py','-3-'+str(other)]
                    if subprocess.run(cmd+['-c','from sm3 import adapter; adapter()'],capture_output=True).returncode==0:
                        sys.exit(subprocess.call(cmd+['logger.py']+sys.argv[1:]))
                except FileNotFoundError:pass
    sys.exit(main())

