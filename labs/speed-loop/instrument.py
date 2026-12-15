"""[code] Retired: the real instrument is not part of this lab.

The canonical replay with brain calls on would use the household's single live brain slot, which is outside this lab's
fake-backend-only scope. The body was removed (git keeps history); this stub only refuses, and nothing here imports
service code, opens a socket or starts a model.
"""
import sys

REFUSAL = 'Real measurement is not part of this lab yet, so nothing was measured and the live brain was not used.'

if __name__ == '__main__':
    print(REFUSAL, file=sys.stderr)
    sys.exit(2)
