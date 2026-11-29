"""DSH declaration projection. Sources own metadata; this module only renders it."""
import hashlib
import json


def entry(identifier,capability,effect,description,parameters,delegation):
    definition={'name':identifier.replace('.','_'),'description':description,
                'parameters':parameters,'output':{'schema':{}}}
    return {'id':identifier,'capability':capability,'effect':effect,'available':True,
            'version':hashlib.sha256(json.dumps(definition,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest(),
            'definition':definition,'delegation':delegation}


def introduction(rows):
    """Stable, concise purposes only; no execution schemas or transport metadata."""
    groups={}
    for row in sorted(rows,key=lambda value:value['id']):
        meta=row.get('delegation')
        if not isinstance(meta,dict) or not all(isinstance(meta.get(k),str) and meta[k].strip() for k in ('group','description')):
            raise ValueError('dsh_delegation_metadata_missing')
        purposes=groups.setdefault(meta['group'],[])
        if meta['description'] not in purposes:purposes.append(meta['description'])
    return '；'.join(group+'：'+'、'.join(groups[group]) for group in sorted(groups))
