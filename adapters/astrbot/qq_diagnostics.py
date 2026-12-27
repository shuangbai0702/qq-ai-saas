"""Public factual diagnostics; exception messages and secrets never cross here."""
import hashlib


def failure_notice(error_type=None, *, stage='model', reference='', partial=False, failure_category=None, offer_force_compress=False):
    if error_type=='CompressionAdministratorRequired':
        cause={'format':'模型返回格式错误','upstream':'上游接口异常','timeout':'模型等待超时','internal':'本地处理异常'}.get(failure_category,'原因待核查')
        text='上下文压缩连续失败（'+cause+'），请联系管理员。历史已保留，未执行有损回退。'
        if reference:text+=' 排查编号：'+hashlib.sha256(str(reference).encode()).hexdigest()[:10]
        return text
    phases={'model':'模型回复','context':'上下文恢复','delegation':'委托执行','tool':'工具执行','worker':'后台任务','send':'QQ回复发送','compression':'上下文压缩','database':'资料读取'}
    phase=phases.get(stage,'本次处理')
    if offer_force_compress and stage=='model':
        if failure_category=='content_filter':
            detail='上游模型触发了内容安全审核拦截（当前对话上下文中可能包含被上游拒收的敏感内容），后续对话可能继续被拒。'
        elif failure_category=='context_capacity':
            detail='上游模型拒绝了当前上下文请求（可能已超出模型上下文容量限制）。'
        else:
            detail='上游模型拒绝了当前上下文请求（可能包含上游不接受的内容或状态）。'
        text=phase+'未完成。'+detail
        text+='如需立即强制压缩当前上下文并重建对话，请直接回复「请帮我强制压缩」；收到确认后将为你执行强制压缩。'
        if reference:text+=' 排查编号：'+hashlib.sha256(str(reference).encode()).hexdigest()[:10]
        return text
    if error_type in ('TimeoutError','APITimeoutError','ReadTimeout','ConnectTimeout','ServerTimeoutError'):
        detail='等待响应超时，未取得完整结果。'
    elif error_type=='IncompleteStream':detail='模型响应中断，未取得完整结果。'
    elif error_type=='RateLimitError':detail='模型服务暂时限流，未取得完整回复。'
    elif error_type in ('AuthenticationError','PermissionDeniedError'):detail='模型服务拒绝了当前认证或权限，需要管理员检查配置。'
    elif failure_category=='content_filter':detail='上游模型触发了内容安全审核拦截，本次未能生成回复。'
    elif failure_category=='context_capacity':detail='当前上下文超出了上游模型容量限制，本次未能生成回复。'
    elif stage=='delegation' and error_type=='dsh_continue_session_missing':
        detail='未在当前消息的同一轮次中找到可续接的原委托会话（continue_task 仅限同一条消息内续接刚发起的委托，新消息请省略 continue_task 直接发起新委托；DSH 与联网能力本身正常）。'
    elif stage=='delegation' and error_type in ('invalid_dsh_task_continuation','dsh_invalid_continuation'):
        detail='continue_task 参数无效（不能与 image 同时使用或为空/超长）；DSH 本身正常，请省略 continue_task 重新发起委托。'
    elif stage=='delegation' and error_type=='invalid_delegation_goal':
        detail='委托目标 goal 为空或超长，请填写明确的查询或操作目标后重新调用。'
    elif stage=='delegation' and error_type=='invalid_dsh_image_selection':
        detail='image 参数格式无效（仅支持当前会话的 event_id 与从 1 开始的 positions）；若不需要识图请省略 image 参数。'
    elif stage=='delegation' and error_type=='dsh_image_not_authorized':
        detail='当前模式或配置不支持委托识图（image 仅在前台聊天且已启用识图能力时可用）；文本联网或普通任务请省略 image 参数。'
    elif stage=='context':detail='现有上下文尚未能安全接续，已保留历史，需要管理员检查恢复状态。'
    else:detail='没有正常完成，当前没有可确认的完整结果。'
    text=phase+'未完成。'+detail
    if partial:text+='已确认发送的内容保留，其余部分未确认；不会自动重发已确认部分。'
    else:text+='本次尚未生成完整答复。'
    text+='如果涉及已提交的操作，请先核对回执，不要重复提交；单纯查询可稍后再试。'
    if reference:text+=' 排查编号：'+hashlib.sha256(str(reference).encode()).hexdigest()[:10]
    return text
