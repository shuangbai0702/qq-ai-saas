"""A checkpoint reads its committed Journal, never a reconstructed transcript.

The returned captures serve attribution/retirement only. Model prose occurs
once in context; unadopted ingress is not an input to this module.
"""
import copy
import hashlib
import json

from context_protocol import model_json,source,system_head,is_note
from journal_storage import read_snapshot
from memory_policy import origin


def has_unreplied_dynamic_tail(db,scope):
    """Read-only check: does the ready Journal contain dynamic source messages
    after the last assistant turn (or after the base zone if no assistant turn)?"""
    snapshot=read_snapshot(db,model_json(scope),ready=True)
    if not snapshot or not isinstance(snapshot.get('wire'),list):return False
    wire=snapshot['wire']
    head=system_head(wire)
    last_assistant=max((i for i,m in enumerate(wire) if i>=head and isinstance(m,dict) and m.get('role')=='assistant'),default=head-1)
    return any(source(m) for m in wire[last_assistant+1:])


def read(db,scope,rows,*,include_unreplied_tail=False):
    key=model_json(scope)
    snapshot=read_snapshot(db,key,ready=True)
    if not snapshot or not isinstance(snapshot.get('wire'),list):
        raise ValueError('semantic_journal_context_unavailable')
    wire=snapshot['wire']
    if not rows:
        if not include_unreplied_tail:raise ValueError('semantic_journal_completed_round_missing')
        head=system_head(wire)
        if any(isinstance(m,dict) and m.get('role')=='assistant' for m in wire[head:]):
            raise ValueError('semantic_journal_completed_round_missing')
        if not any(source(m) for m in wire[head:]):
            raise ValueError('semantic_journal_completed_round_missing')
        end=len(wire)
    else:
        anchors={origin(scope,row[2]) for row in rows}
        positions=[i for i,message in enumerate(wire) if (o:=source(message)) and
                   (o['scope'],str(o['event_id'])) in anchors]
        present={(o['scope'],str(o['event_id'])) for message in wire if (o:=source(message))}
        if not anchors or not anchors<=present:raise ValueError('semantic_journal_completed_round_missing')
        # New work can already have durable custody after this batch's last round.
        # Its tail is retained by the original Journal, not retired or summarized.
        end=next((i for i in range(max(positions)+1,len(wire)) if source(wire[i])),len(wire))
        if include_unreplied_tail and end<len(wire) and not any(isinstance(m,dict) and m.get('role')=='assistant' for m in wire[end:]):
            end=len(wire)
    sealed=end<len(wire)
    wire=copy.deepcopy(wire[:end])
    from summary_material import snapshots
    captures=snapshots(wire,scope,db=db)
    materials={item['event']:item for item in captures}
    payload=[]
    import message_provenance
    for item in captures:
        o=source({'role':'user','content':item['text']})
        payload.append({'event':item['event'],'sender_id':item['subject'],
                        'user':item['text'],'bot':item.get('native_reply') or '',
                        'at':o.get('at') if o else None,
                        'source':message_provenance.get(db,scope,item['event'])})
    proof=db.execute('SELECT sha FROM fishbot_readonly_journals WHERE scope=? AND state=\'ready\'',(key,)).fetchone()
    if not proof:raise ValueError('semantic_journal_context_unavailable')
    return {'wire':wire,'materials':materials,'payload':payload,
            'journal_proof':{'scope':key,'sha':proof[0],'length':len(wire),
                             'prefix_sha':hashlib.sha256(model_json(wire).encode()).hexdigest(),'sealed':sealed}}


def verify(db,proof):
    row=db.execute('SELECT sha,state FROM fishbot_readonly_journals WHERE scope=?',(proof['scope'],)).fetchone()
    if row==(proof['sha'],'ready'):return
    snapshot=read_snapshot(db,proof['scope'],ready=True)
    wire=snapshot.get('wire') if snapshot else None
    end=proof['length']
    # An independent later batch may append after this fixed prefix. A late
    # completion of this batch must instead be read by the next fresh request.
    if (isinstance(wire,list) and len(wire)>=end and
        hashlib.sha256(model_json(wire[:end]).encode()).hexdigest()==proof['prefix_sha'] and
        (proof['sealed'] or len(wire)>end and source(wire[end]))):return
    raise ValueError('semantic_journal_snapshot_changed')


def model_view(wire,scope):
    """Keep physical order/roles/tool adjacency; attach each actual image once.

    Config-owned System/Persona/cards remain configuration, not learned memory.
    The existing Note remains data. No submitted Journal byte is modified.
    """
    head=system_head(wire)
    messages=copy.deepcopy([message for i,message in enumerate(wire) if i>=head or is_note(message)])
    images=[]
    for message in messages:
        # Private provider reasoning is continuation metadata, never dialogue
        # evidence. Strip it only on the compression copy, not the live wire.
        if message.get('role')=='assistant':
            message.pop('reasoning_content',None)
        if (o:=source(message)):
            message['event']=model_json([o['scope'],str(o['event_id'])]) if scope=='bot_shared' else str(o['event_id'])
        parts=message.get('content')
        if not isinstance(parts,list):continue
        for i,part in enumerate(parts):
            if not isinstance(part,dict) or part.get('type')!='image_url':continue
            if not isinstance(part.get('image_url'),dict):continue
            image=part['image_url'].get('url')
            if not isinstance(image,str):continue
            if image not in images:images.append(image)
            parts[i]={'type':'image_ref','position':images.index(image)+1,
                      **({'image_url':{k:v for k,v in part['image_url'].items() if k!='url'}} if len(part['image_url'])>1 else {}),
                      **({k:v for k,v in part.items() if k not in ('type','image_url')})}
    return messages,images


_REDACTED_TAIL_NOTE='[该未获回复消息因触发上游内容安全审核，压缩时已脱敏省略]'


def _redact_source_text(text):
    from context_protocol import SOURCE
    if not isinstance(text,str):return text,False
    if text.startswith(SOURCE):
        header,sep,body=text.partition('\n')
        try:
            meta=json.loads(header[len(SOURCE):])
        except Exception:
            meta=None
        if isinstance(meta,dict):
            if meta.get('kind')=='platform_service_not_user':return text,False
            if isinstance(meta.get('reply_to'),dict) and 'text' in meta['reply_to']:
                meta['reply_to']={**meta['reply_to'],'text':_REDACTED_TAIL_NOTE}
            new_text=SOURCE+model_json(meta)+'\n'+_REDACTED_TAIL_NOTE
            return new_text,new_text!=text
        new_text=header+sep+_REDACTED_TAIL_NOTE if sep else _REDACTED_TAIL_NOTE
        return new_text,new_text!=text
    return text,False


def redact_unreplied_tail(messages,images=None):
    """Redact only unreplied user messages after the last assistant turn on the
    compression copy, preserving all completed conversation turns and live Journal."""
    result=copy.deepcopy(messages)
    last_assistant=max((i for i,m in enumerate(result) if isinstance(m,dict) and m.get('role')=='assistant'),default=-1)
    start=last_assistant+1 if last_assistant>=0 else 0
    if start>=len(result):
        return result,list(images or []),False
    changed=False
    for i in range(start,len(result)):
        msg=result[i]
        if not isinstance(msg,dict) or msg.get('role')!='user':continue
        content=msg.get('content')
        if isinstance(content,str):
            redacted,mod=_redact_source_text(content)
            if mod:msg['content']=redacted;changed=True
        elif isinstance(content,list):
            new_parts=[]
            for part in content:
                if not isinstance(part,dict):new_parts.append(part);continue
                if part.get('type')=='image_ref':changed=True;continue
                if part.get('type')=='text':
                    redacted,mod=_redact_source_text(part.get('text'))
                    if mod:part={**part,'text':redacted};changed=True
                new_parts.append(part)
            msg['content']=new_parts
    old_images=list(images or [])
    if not old_images:return result,[],changed
    kept_images=[];mapping={}
    for msg in result:
        parts=msg.get('content') if isinstance(msg,dict) else None
        if not isinstance(parts,list):continue
        for part in parts:
            if not isinstance(part,dict) or part.get('type')!='image_ref':continue
            pos=part.get('position')
            if type(pos) is int and 1<=pos<=len(old_images):
                if pos not in mapping:
                    kept_images.append(old_images[pos-1])
                    mapping[pos]=len(kept_images)
                part['position']=mapping[pos]
    return result,kept_images,changed


def _supplement(row,shown,keys,aliases=None):
    if shown is None:return copy.deepcopy(row)
    aliases=aliases or {}
    missing={key:value for key,value in row.items() if
             aliases.get(key,key) not in shown or shown[aliases.get(key,key)]!=value}
    return {**{key:row[key] for key in keys},**missing,'in_context':True} if missing else None


def cognition_view(wire,state,previous_products,core,commitments):
    """Only supplement cognitive fields not already visible in this Journal.

    Versions remain host-owned write targets. Omission here never deletes a
    product or changes the full snapshots used by the commit CAS.
    """
    from person_memory import visible
    from context_protocol import FOUNDATION_CURRENT
    from memory_model_view import expand
    people=visible(wire)
    existing=copy.deepcopy(state)
    existing['facts']=[extra for row in existing.get('facts',[]) if (extra:=_supplement(row,next(
        (fact for fact in people.get(str(row['subject']),{}).get('facts',[]) if
         all(fact.get(k)==row.get(k) for k in ('name','value','kind'))),None),('subject','name'),
        {'scope':'source_scope','event':'source_event','updated':'remembered_at'}))]
    existing['relations']=[extra for row in existing.get('relations',[]) if (extra:=_supplement(
        row,people.get(str(row['subject']),{}).get('relation'),('subject',),{'scope':'source_scope','expires':'emotion_expires'}))]
    shown={};claims={};expressions={}
    note=None
    for message in wire:
        content=message.get('content')
        if not isinstance(content,str):continue
        if is_note(message):
            note=expand(json.loads(content.split('\n',1)[1])).get('core_note')
        elif message.get('role')=='user' and content.startswith(FOUNDATION_CURRENT+'\n'):
            data=expand(json.loads(content.split('\n',1)[1]))
            for summary in data.get('conversation_summaries',[]):
                # Foundation summary_item and the persistent product use
                # different names. Only compare fields actually in the wire.
                prior={'text':summary.get('summary',summary.get('text')),
                       'claims':summary.get('protected_claims',summary.get('claims',[]))}
                if summary.get('id') is not None:shown[summary['id']]=prior
                claims.update((claim['id'],claim) for claim in prior['claims'] if 'id' in claim)
            expressions.update(((row['source_scope'],row['expression']),row) for row in data.get('expression_hints',[]))
    products=copy.deepcopy(previous_products)
    for product in products:
        prior=shown.get(product['id'])
        if prior and prior['text'] is not None and prior['text']==product.get('text'):
            product.pop('text')
            if product.get('claims')==prior['claims']:product.pop('claims')
            product['in_context']=True
    for product in existing.get('products',{}).get('expression',[]):
        target=product['target'];prior=expressions.get((target['scope'],target['expression']))
        if prior:
            for field in ('situation','updated'):
                if field in prior and product['value'].get(field)==prior[field]:product['value'].pop(field,None)
            product['in_context']=True
    core_view=_supplement(core,note,()) or {'in_context':True}
    claim_views=[_supplement(claim,claims.get(claim['id']),('id',)) or {'id':claim['id'],'in_context':True} for claim in commitments]
    return existing,products,core_view,claim_views
