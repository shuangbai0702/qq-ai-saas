"""Last-resort, explicitly lossy products for a due formal checkpoint.

No provider, alternate history store, fabricated fact or delivery receipt. The
normal checkpoint transaction and Journal writer still own commit/retirement.
"""
import json
from memory_policy import origin
# Temporarily suspended by the owner on 2026-12-06. Normal requests/retries
# have bounded retries/idle waits; active streams have no total timer. A failed
# request must not grant history retirement permission.
LOSSY_FALLBACK_ENABLED=False


def context(db,scope,rows,*,include_unreplied_tail=False):
    """Fence each real completed input, even when semantic preparation failed.

    Unreadable/conflicting material is declared missing, never made complete.
    Only these exact members acquire retirement permission; unrelated or owned
    inputs retain their existing responsibility and cannot be swept away.
    """
    from semantic_batch import load,cleanup_inputs
    from summary_context import read
    try:
        journal=read(db,scope,rows,include_unreplied_tail=include_unreplied_tail)
    except (ValueError,TypeError,KeyError,json.JSONDecodeError):
        journal=None
    materials=dict(journal['materials']) if journal else {};discarded=[]
    for row in rows:
        if row[2] in materials:continue
        item={'event':row[2],'sender_id':row[1]}
        try:
            captures,_,_=load(db,scope,[item])
            materials.update(captures)
        except (ValueError,TypeError,KeyError,json.JSONDecodeError):
            channel,_=origin(scope,row[2])
            discarded.append({'event':row[2],'source_scope':channel,'sender_ids':[],
                              'missing':'incomplete_original','available_text':[],
                              'available_reply':[],'available_observations':[],'images':[]})
    cutoffs=[r[5] for r in rows if isinstance(r[5],(int,float))]
    if include_unreplied_tail and journal:
        cutoffs.extend(item['at'] for item in journal.get('payload',[]) if isinstance(item.get('at'),(int,float)))
    if cutoffs:
        discarded.extend(cleanup_inputs(db,scope,max(cutoffs),known=set(materials)|{item['event'] for item in discarded},include_shared_inputs=include_unreplied_tail))
    return {'previous_products':[],'previous_dependency':None,'replaced_product_ids':[],
            'payload':[],'author_payload':[],'before':None,'materials':materials,
            'learning_batches':[],'learning_epoch':None,'prior_claims':[],
            'discarded':discarded,'discard_stamp':None,
            'journal_proof':journal['journal_proof'] if journal else None,
            'degraded':True}


def product(rows,*,content_filter=False,unreplied_only=False):
    if unreplied_only:
        return {'summary':'本批无已完成对话轮次，因未回复消息触发上游内容安全审核导致上下文阻塞，经主人/管理员确认已清理阻塞尾部并重建上下文；既有长期记忆保持原状。'}
    if content_filter:
        return {'summary':f'本批{len(rows)}个已完成业务轮在强制压缩时因上游内容安全审核拦截，经主人/管理员确认执行了有损检查点以恢复对话；本批新增经历未完成语义提炼，细节未保留。既有长期记忆保持原状；外部操作是否完成仍以真实回执账本为准。'}
    return {'summary':f'本批{len(rows)}个已完成业务轮压缩发生故障，已执行有损检查点；本批新增经历未完成语义提炼，细节未保留。既有认知保持原状；外部操作是否完成仍以真实回执账本为准。'}
