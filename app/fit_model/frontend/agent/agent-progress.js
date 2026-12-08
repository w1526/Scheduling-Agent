'use strict';
window.CareAgentProgress = function ({container, followups, items, date, node, onReuse, coordinationPath, focusedSubmission}) {
  container.replaceChildren();followups.replaceChildren();
  const waiting=items.flatMap(item=>item.followups);
  if(waiting.length) {
    followups.append(node('h3','已加载需求的待处理事项'));
    for(const item of waiting) {
      const line=node('p',undefined,'followup-item');
      line.append(node('strong',(item.owner==='USER'?'请您补充：':'请站点处理：')+item.title),node('span',item.detail));
      followups.append(line);
    }
  } else if(items.length)followups.append(node('p','已加载记录没有待处理事项；可以展开下方记录核对具体结果。'));
  if(!items.length)container.append(node('p','还没有可查看的已提交需求。新需求提交后，可在这里跟踪后续进度。'));
  for(const item of items) {
    const card=node('details',undefined,'request-progress');card.dataset.submissionId=item.submission_id;
    card.open=item.submission_id===focusedSubmission;
    card.append(node('summary',item.label+' · '+(item.request.items||[]).join('、')));
    card.append(node('p',item.explanation),node('small','需求编号：'+item.task_id+' · 提交于 '+date(item.submitted_at)));
    if(item.request.start)card.append(node('p','申请时间范围：'+date(item.request.start)+' 至 '+date(item.request.end)));
    for(const review of item.intake.reviews)card.append(node('p','站点意见：'+review.reason));
    if(item.intake.status==='APPROVED'&&coordinationPath){
      const change=node('a','查看或申请需求变更');
      change.href=coordinationPath+'?'+new URLSearchParams({submission_id:item.submission_id});
      card.append(change);
    }
    if(item.proposal) {
      if(item.proposal.suggested_time)card.append(node('p','建议时间：'+date(item.proposal.suggested_time.start)+' 至 '+date(item.proposal.suggested_time.end)));
      card.append(node('p',item.proposal.explanation));
    }
    for(const arrangement of item.arrangements) {
      const block=node('div',undefined,'arrangement-progress');
      block.append(node('h3',arrangement.label),node('p',arrangement.explanation));
      block.append(node('p','约定时间：'+date(arrangement.start)+' 至 '+date(arrangement.end)));
      if(arrangement.participants.length)block.append(node('p',arrangement.participants.map(person=>person.role+'：'+person.name).join('；')));
      if(arrangement.cancellation_reason)block.append(node('p','安排取消原因：'+arrangement.cancellation_reason));
      const service=arrangement.service;
      if(service) {
        if(service.started_at)block.append(node('p','实际开始：'+date(service.started_at)));
        if(service.ended_at)block.append(node('p','实际结束：'+date(service.ended_at)));
        if(service.completion_note)block.append(node('p','完工说明：'+service.completion_note));
        for(const record of service.completion_history)block.append(node('p','完成核实记录：'+record.note+'（'+date(record.occurred_at)+'）'));
      }
      card.append(block);
    }
    if(item.closure)card.append(node('p','需求收尾原因：'+(item.closure.reason||'请联系站点核对')));
    card.append(node('p',item.notification.message,'progress-notification'));
    if(!['PENDING','RETURNED'].includes(item.intake.status)||item.can_revise) {
      const again=node('button',item.can_revise?'补充此退回申请':'复用此需求内容');again.type='button';
      again.onclick=()=>onReuse(item);card.append(again);
    }
    container.append(card);
  }
};
