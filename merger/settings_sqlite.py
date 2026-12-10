from .settings import *

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}

# this is for exporting data from sqlite

# python.exe -Xutf8 manage.py dumpdata --settings=merger.settings_sqlite --natural-foreign --natural-primary -e contenttypes -e auth.Permission -e sessions.Session -e request_logs -o core.json

# python.exe -c "import re; s=open('core.json','r',encoding='utf-8').read(); s=re.sub(r'\\+u0000','',s).replace('\x00',''); open('core_clean.json','w',encoding='utf-8').write(s); print('Cleaned!')"

# python.exe manage.py loaddata logs.json

# copy this reset_sequences.sql and paste into query tool n run (this command is for set the ID , so next time we create /add somthing new no duplicate key error comes )