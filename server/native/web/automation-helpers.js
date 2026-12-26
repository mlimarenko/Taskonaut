import { formatDate, t as tTranslate } from './i18n';
export const automationDefaultSchedule = () => ({frequency:'weekdays',time:'09:00',weekday:1,timezone:Intl.DateTimeFormat().resolvedOptions().timeZone||'UTC'});
export function automationTriggers(d) {
  return d.triggers || [{id:'default',...(d.event?{event:d.event}:{schedule:d.timing||automationDefaultSchedule()})}];
}
export const automationSources = {schedule:'Schedule',session:'Taskonaut sessions',slack:'Slack',github:'GitHub',gitlab:'GitLab',planfix:'Planfix',youtrack:'YouTrack',linear:'Linear',jira:'Jira',pylon:'Pylon',pagerduty:'PagerDuty',webhook:'Generic webhook'};
export function automationSourceLabel(source) {
  if(source==='schedule')return tTranslate('automation.sourceSchedule');
  if(source==='session')return tTranslate('automation.sourceSessions');
  if(source==='webhook')return tTranslate('automation.sourceWebhook');
  return Object.hasOwn(automationSources,source)?automationSources[source]:source;
}
export const automationEventFields = {
  session:[['session_id','Session ID (optional)','Leave blank for all shared sessions'],['text_contains','Message contains (optional)','error'],['text_starts_with','Message starts with (optional)','bug:']],
  github:[['repository','Repository','BerriAI/litellm',true],['action','Action (optional)','opened, labeled, closed…'],['label','Label (optional)','bug'],['branch','Branch (optional)','main'],['conclusion','CI conclusion (optional)','failure'],['text_contains','Text contains (optional)','investigate']],
  gitlab:[['repository','Project path','group/project',true],['repository_id','GitLab project ID','123',true],['mention','Mention (optional)','@agent'],['action','Action (optional)','open, update, merge…'],['status','Status (optional)','failed'],['branch','Branch (optional)','main'],['text_contains','Text contains (optional)','investigate']],
  planfix:[['account','Planfix account','https://acme.planfix.com/rest',true],['project','Project number','7',true]],
  youtrack:[['project','Project','0-1',true],['mention','Mention (optional)','@agent'],['text_contains','Text contains (optional)','investigate']],
  linear:[['team_id','Team ID','Linear team UUID',true],['assignee_id','Assignee ID (optional)','Linear user UUID'],['label_id','Label ID (optional)','Linear label UUID'],['status','Status ID (optional)','Linear state UUID'],['priority','Priority (optional)','0–4']],
  jira:[['project','Project key (optional)','ENG'],['assignee_id','Assignee account ID (optional)','Account ID'],['label','Label (optional)','taskonaut'],['status','Status (optional)','In Progress'],['epic','Epic / parent key (optional)','ENG-123'],['text_contains','Text contains (optional)','investigate']],
  pylon:[['label','Tag (optional)','bug'],['status','Status (optional)','open']],
  pagerduty:[['service_id','Service ID (optional)','PABC123'],['urgency','Urgency (optional)','high'],['status','Status (optional)','triggered']],
  slack:[['channel_id','Channel ID (optional with another filter)','C0123456789'],['text_contains','Message contains (optional)','investigate'],['text_starts_with','Message starts with (optional)','!taskonaut'],['reaction','Reaction name (required for reactions)','rotating_light']],
  webhook:[['payload_pattern','Payload matches regex (optional)','"priority":\\s*"high"']]
};
export const automationUniversalFilterFields = [
  ['mention_handles', 'automation.filterMentionHandles', '@agent, @reviewer'],
  ['mention_fields', 'automation.filterMentionFields', 'title, description, comment, body, note, text'],
  ['labels_any', 'automation.filterLabelsAny', 'bug, urgent'],
  ['labels_all', 'automation.filterLabelsAll', 'triage, ready'],
  ['states', 'automation.filterStates', 'open, opened'],
  ['exclude_authors', 'automation.filterExcludeAuthors', 'dependabot, renovate'],
  ['branches', 'automation.filterBranches', 'main, release/*'],
  ['target_branches', 'automation.filterTargetBranches', 'main, release/*'],
  ['path_globs', 'automation.filterPathGlobs', 'server/**, docs/*.md'],
  ['regex_match', 'automation.filterRegexMatch', 'hotfix|incident'],
];
export const automationWebhookAuthModes = [
  ['auto', 'automation.webhookAuthAuto'],
  ['bearer', 'automation.webhookAuthBearer'],
  ['hmac_sha256', 'automation.webhookAuthHmac'],
  ['taskonaut_hmac', 'automation.webhookAuthTaskonaut'],
];
export const automationEnvelopeFields = [
  ['event_type', 'automation.envEventType', 'event'],
  ['action', 'automation.envAction', 'action'],
  ['resource_type', 'automation.envResourceType', 'resource.type'],
  ['resource_id', 'automation.envResourceId', 'resource.id'],
  ['url', 'automation.envUrl', 'resource.url'],
  ['actor_username', 'automation.envActorUsername', 'sender.username'],
  ['actor_id', 'automation.envActorId', 'sender.id'],
  ['actor_is_bot', 'automation.envActorIsBot', 'sender.is_bot'],
  ['actor_is_system', 'automation.envActorIsSystem', 'sender.is_system'],
  ['title', 'automation.envTitle', 'data.title'],
  ['description', 'automation.envDescription', 'data.description'],
  ['comment', 'automation.envComment', 'comment.body'],
  ['body', 'automation.envBody', 'data.body'],
  ['labels', 'automation.envLabels', 'data.labels'],
  ['state', 'automation.envState', 'data.state'],
  ['conclusion', 'automation.envConclusion', 'data.conclusion'],
  ['branch', 'automation.envBranch', 'ref.branch'],
  ['target_branch', 'automation.envTargetBranch', 'ref.target_branch'],
  ['sha', 'automation.envSha', 'ref.sha'],
  ['paths', 'automation.envPaths', 'changed_files'],
];
export function automationFieldLabel(label) {
  const labels={
    'Session ID (optional)':tTranslate('automation.fieldSessionId'), 'Message contains (optional)':tTranslate('automation.fieldMessageContains'),
    'Message starts with (optional)':tTranslate('automation.fieldMessageStarts'), 'Repository':tTranslate('automation.repository'),
    'Project':tTranslate('automation.fieldProject'),
    'Project path':tTranslate('automation.fieldProjectPath'), 'GitLab project ID':tTranslate('automation.fieldGitlabProjectId'),
    'Planfix account':tTranslate('automation.fieldPlanfixAccount'), 'Project number':tTranslate('automation.fieldPlanfixProject'),
    'Mention (optional)':tTranslate('automation.fieldMention'), 'Action (optional)':tTranslate('automation.fieldAction'),
    'Label (optional)':tTranslate('automation.fieldLabel'), 'Branch (optional)':tTranslate('automation.fieldBranch'),
    'CI conclusion (optional)':tTranslate('automation.fieldConclusion'), 'Text contains (optional)':tTranslate('automation.fieldTextContains'),
    'Status (optional)':tTranslate('automation.fieldStatus'), 'Team ID':tTranslate('automation.fieldTeamId'),
    'Assignee ID (optional)':tTranslate('automation.fieldAssigneeId'), 'Label ID (optional)':tTranslate('automation.fieldLabelId'),
    'Status ID (optional)':tTranslate('automation.fieldStatusId'), 'Priority (optional)':tTranslate('automation.fieldPriority'),
    'Project key (optional)':tTranslate('automation.fieldProjectKey'), 'Assignee account ID (optional)':tTranslate('automation.fieldAssigneeAccount'),
    'Epic / parent key (optional)':tTranslate('automation.fieldEpic'), 'Tag (optional)':tTranslate('automation.fieldTag'),
    'Service ID (optional)':tTranslate('automation.fieldServiceId'), 'Urgency (optional)':tTranslate('automation.fieldUrgency'),
    'Channel ID (optional with another filter)':tTranslate('automation.fieldChannelId'),
    'Reaction name (required for reactions)':tTranslate('automation.fieldReaction'), 'Payload matches regex (optional)':tTranslate('automation.fieldPayloadRegex'),
    'automation.filterMentionHandles':tTranslate('automation.filterMentionHandles'),
    'automation.filterMentionFields':tTranslate('automation.filterMentionFields'),
    'automation.filterLabelsAny':tTranslate('automation.filterLabelsAny'),
    'automation.filterLabelsAll':tTranslate('automation.filterLabelsAll'),
    'automation.filterStates':tTranslate('automation.filterStates'),
    'automation.filterExcludeAuthors':tTranslate('automation.filterExcludeAuthors'),
    'automation.filterBranches':tTranslate('automation.filterBranches'),
    'automation.filterTargetBranches':tTranslate('automation.filterTargetBranches'),
    'automation.filterPathGlobs':tTranslate('automation.filterPathGlobs'),
    'automation.filterRegexMatch':tTranslate('automation.filterRegexMatch'),
    'automation.webhookAuthAuto':tTranslate('automation.webhookAuthAuto'),
    'automation.webhookAuthBearer':tTranslate('automation.webhookAuthBearer'),
    'automation.webhookAuthHmac':tTranslate('automation.webhookAuthHmac'),
    'automation.webhookAuthTaskonaut':tTranslate('automation.webhookAuthTaskonaut'),
    'automation.envEventType':tTranslate('automation.envEventType'),
    'automation.envAction':tTranslate('automation.envAction'),
    'automation.envResourceType':tTranslate('automation.envResourceType'),
    'automation.envResourceId':tTranslate('automation.envResourceId'),
    'automation.envUrl':tTranslate('automation.envUrl'),
    'automation.envActorUsername':tTranslate('automation.envActorUsername'),
    'automation.envActorId':tTranslate('automation.envActorId'),
    'automation.envActorIsBot':tTranslate('automation.envActorIsBot'),
    'automation.envActorIsSystem':tTranslate('automation.envActorIsSystem'),
    'automation.envTitle':tTranslate('automation.envTitle'),
    'automation.envDescription':tTranslate('automation.envDescription'),
    'automation.envComment':tTranslate('automation.envComment'),
    'automation.envBody':tTranslate('automation.envBody'),
    'automation.envLabels':tTranslate('automation.envLabels'),
    'automation.envState':tTranslate('automation.envState'),
    'automation.envConclusion':tTranslate('automation.envConclusion'),
    'automation.envBranch':tTranslate('automation.envBranch'),
    'automation.envTargetBranch':tTranslate('automation.envTargetBranch'),
    'automation.envSha':tTranslate('automation.envSha'),
    'automation.envPaths':tTranslate('automation.envPaths'),
  };
  return Object.hasOwn(labels,label)?labels[label]:label;
}
export function automationFieldPlaceholder(value) {
  const labels={
    'Leave blank for all shared sessions':tTranslate('automation.placeholderAllSessions'),
    'Linear team UUID':tTranslate('automation.placeholderLinearTeam'),
    'Linear user UUID':tTranslate('automation.placeholderLinearUser'),
    'Linear label UUID':tTranslate('automation.placeholderLinearLabel'),
    'Linear state UUID':tTranslate('automation.placeholderLinearState'),
    'Account ID':tTranslate('automation.placeholderAccountId'),
  };
  return Object.hasOwn(labels,value)?labels[value]:value;
}
const automationSetupTokens={
  pylon:'Authorization: Bearer <secret>',
  webhook:'Authorization: Bearer <secret>'
};
export function automationSetupNote(provider) {
  switch(provider) {
    case 'github': return tTranslate('automation.setupGithub');
    case 'gitlab': return tTranslate('automation.setupGitlab');
    case 'planfix': return tTranslate('automation.setupPlanfix');
    case 'linear': return tTranslate('automation.setupLinear');
    case 'jira': return tTranslate('automation.setupJira');
    case 'pagerduty': return tTranslate('automation.setupPagerduty');
    case 'pylon': return tTranslate('automation.setupPylon',{authorization:automationSetupTokens.pylon});
    case 'webhook': return tTranslate('automation.setupWebhook',{authorization:automationSetupTokens.webhook});
    default: return '';
  }
}

export function automationTiming(t) {
  if(t.frequency==='once')return tTranslate('automation.onceAt',{date:formatDate(t.run_at,{dateStyle:'medium',timeStyle:'short'})});
  if(t.frequency==='cron')return t.cron+' · '+t.timezone;
  const day=t.frequency==='weekly'&&Number.isInteger(t.weekday)&&t.weekday>=0&&t.weekday<=6?formatDate(new Date(Date.UTC(2024,0,7+t.weekday)),{weekday:'long',timeZone:'UTC'}):'';
  return (t.frequency==='hourly'?tTranslate('automation.hourlyAt',{time:':'+t.time.slice(3)}):t.frequency==='weekdays'?tTranslate('automation.weekdaysAt',{time:t.time}):t.frequency==='weekly'?tTranslate('automation.weeklyAt',{day,time:t.time}):tTranslate('automation.dailyAt',{time:t.time}))+` · ${t.timezone}`;
}
export function automationHistoryMerge(first, second) {
  // The cursor already orders equal timestamps. A browser collation can move a new run ahead of that boundary.
  return [...new Map([...first, ...second].map(row => [row.occurrence, row])).values()];
}
export const automationRunStatus = r => {
  const status=r.status||r.outcome;
  const labels={idle:()=>tTranslate('automation.runCompleted'),completed:()=>tTranslate('automation.runCompleted'),included:()=>tTranslate('automation.runCompleted'),pending:()=>tTranslate('automation.pending'),queued:()=>tTranslate('automation.runQueued'),running:()=>tTranslate('automation.runRunning'),starting:()=>tTranslate('automation.runRunning'),saving:()=>tTranslate('automation.runRunning'),resumed:()=>tTranslate('automation.runRunning'),started:()=>tTranslate('automation.started'),admitted:()=>tTranslate('automation.admitted'),accepted:()=>tTranslate('automation.admitted'),waiting:()=>tTranslate('automation.runWaiting'),failed:()=>tTranslate('automation.runFailed'),blocked:()=>tTranslate('automation.blocked'),denied:()=>tTranslate('automation.denied'),interrupted:()=>tTranslate('automation.runInterrupted'),skipped:()=>tTranslate('automation.runSkipped'),stopped:()=>tTranslate('automation.runStopped'),cancelled:()=>tTranslate('automation.runCancelled'),paused:()=>tTranslate('automation.paused'),ready:()=>tTranslate('automation.ready'),unbound:()=>tTranslate('automation.runUnbound'),already_recorded:()=>tTranslate('automation.runAlreadyRecorded')};
  return Object.hasOwn(labels,status)?labels[status]():status;
};
