"""Read-only recovery eligibility, separate from the latest backup attempt.

The root-owned last-successful pointer records a verified snapshot's ORIGINAL
capture time. Later verification never extends its fixed 36-hour lifetime.
"""
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import stat

MAX_METADATA_BYTES = 64 * 1024
MAX_CAPTURE_AGE_SECONDS = 36 * 3600
IN_PROGRESS_GRACE_SECONDS = 6 * 3600


def _signature(info):
    return (info.st_dev,info.st_ino,info.st_mode,info.st_uid,info.st_gid,
            info.st_size,info.st_mtime_ns,info.st_ctime_ns)


def _pairs(items):
    result={}
    for key,value in items:
        if key in result:raise ValueError('Duplicate backup metadata field')
        result[key]=value
    return result


def _read(path):
    """Read one bounded ordinary owned file without following a leaf symlink."""
    try:
        before=path.lstat()
    except FileNotFoundError:
        return None,'missing',False
    except OSError as error:
        return None,type(error).__name__,True
    try:
        if (not stat.S_ISREG(before.st_mode) or before.st_uid not in (0,os.geteuid())
                or before.st_mode & 0o022 or before.st_size > MAX_METADATA_BYTES):
            raise ValueError('Unsafe backup metadata file')
        fd=os.open(path,os.O_RDONLY | os.O_NONBLOCK | getattr(os,'O_NOFOLLOW',0))
        with os.fdopen(fd,'rb') as stream:
            if _signature(os.fstat(stream.fileno())) != _signature(before):
                raise ValueError('Backup metadata changed before read')
            raw=stream.read(MAX_METADATA_BYTES+1)
            if (len(raw)>MAX_METADATA_BYTES or _signature(os.fstat(stream.fileno()))!=_signature(before)
                    or _signature(path.lstat())!=_signature(before)):
                raise ValueError('Backup metadata changed during read')
        value=json.loads(raw,object_pairs_hook=_pairs,
                         parse_constant=lambda _:(_ for _ in ()).throw(ValueError('Nonfinite backup metadata')))
        if type(value) is not dict:raise ValueError('Backup metadata must be an object')
        return value,None,True
    except (OSError,ValueError,TypeError,UnicodeError,RecursionError) as error:
        return None,type(error).__name__,True


def timestamp(value):
    if not isinstance(value,str):raise ValueError('Backup timestamp must be explicit')
    parsed=datetime.fromisoformat(value)
    if parsed.tzinfo is None:raise ValueError('Backup timestamp must have a timezone')
    result=parsed.timestamp()
    if not math.isfinite(result):raise ValueError('Invalid backup timestamp')
    return result


def attempt_in_progress(record, *, now):
    """Legacy monitoring grace only; it never grants deployment eligibility."""
    if not isinstance(record,dict) or record.get('status') not in ('staging','uploading'):
        return False
    try:return 0 <= now-timestamp(record['started_at']) <= IN_PROGRESS_GRACE_SECONDS
    except (ValueError,TypeError,KeyError,OverflowError):return False


def select_backup(status_path, *, now):
    """Return private evidence and a recovery bit; never writes or repairs it."""
    if type(now) not in (int,float) or not math.isfinite(now):
        raise ValueError('A finite current time is required')
    status_path=Path(status_path)
    latest,latest_error,_=_read(status_path)
    last,last_error,present=_read(status_path.with_name('last-successful.json'))
    result={'recovery_eligible':False,'last_successful':None,
            'latest_attempt':latest if latest is not None else {'status':'unavailable','error_type':latest_error},
            'warnings':[],'last_successful_error':None,'selection':None,'capture_age_seconds':None}
    if latest_error:
        result['warnings'].append({'code':'LATEST_BACKUP_UNAVAILABLE','error_type':latest_error})
    elif latest.get('status')=='failed':
        result['warnings'].append({'code':'LATEST_BACKUP_FAILED',
            'message':'The latest attempt failed; recovery eligibility uses a separate verified capture.'})
    elif latest.get('status') in ('staging','uploading'):
        result['warnings'].append({'code':('LATEST_BACKUP_IN_PROGRESS' if attempt_in_progress(latest,now=now)
                                          else 'LATEST_BACKUP_IN_PROGRESS_OVERDUE')})
    if present:
        result['selection']='last-successful.json'
        if last_error:
            result['last_successful_error']='LAST_SUCCESSFUL_INVALID'
            result['warnings'].append({'code':'LAST_SUCCESSFUL_INVALID','error_type':last_error})
            return result
        candidate=last
    elif latest is not None and latest.get('status')=='succeeded':
        # Compatibility for a host that has not yet installed a success pointer.
        result['selection']='legacy_successful_latest_attempt'
        candidate=latest
    else:
        result['warnings'].append({'code':'LAST_SUCCESSFUL_MISSING'})
        return result
    result['last_successful']=candidate
    try:
        snapshot=candidate['snapshot_id']
        if candidate.get('status')!='succeeded' or not isinstance(snapshot,str) or not snapshot.strip():
            raise ValueError('Successful snapshot evidence is missing')
        if present:
            if re.fullmatch('[a-f0-9]{64}',snapshot) is None:
                raise ValueError('Last-successful snapshot identity is invalid')
            captured=timestamp(candidate['captured_at'])
        else:
            captured=timestamp(candidate['captured_at'] if 'captured_at' in candidate else candidate['finished_at'])
        age=now-captured
        result['capture_age_seconds']=age
        if age<0:
            result['last_successful_error']='LAST_SUCCESSFUL_FUTURE'
            result['warnings'].append({'code':'LAST_SUCCESSFUL_FUTURE'})
        elif age>MAX_CAPTURE_AGE_SECONDS:
            result['warnings'].append({'code':'LAST_SUCCESSFUL_EXPIRED'})
        else:
            result['recovery_eligible']=True
    except (ValueError,TypeError,KeyError,OverflowError):
        result['last_successful_error']='LAST_SUCCESSFUL_INVALID'
        result['warnings'].append({'code':'LAST_SUCCESSFUL_INVALID'})
    return result
