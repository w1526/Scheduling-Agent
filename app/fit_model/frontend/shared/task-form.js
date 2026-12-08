'use strict';

const taskPreferenceChoices = {
  SMOKING: {label:'吸烟习惯', options:[['NON_SMOKER','不吸烟'],['SMOKER','有吸烟习惯']]},
  GENDER: {label:'性别', options:[['FEMALE','女'],['MALE','男']]},
  INTERACTION_STYLE: {label:'沟通方式', options:[['QUIET','偏安静'],['TALKATIVE','偏健谈']]},
};

function describeTaskOptions(values) {
  return [values.worker_count ? values.worker_count+' 人' : '',
    values.language_requirements?.length ? '必须会'+values.language_requirements.join('、') : '',
    values.professional_requirements?.length ? '必须具备'+values.professional_requirements.join('、') : '',
    ...(values.preferences||[]).map(({dimension_id,target,kind})=>
      (kind==='HARD'?'必须满足：':'优先考虑：')+taskPreferenceChoices[dimension_id].options.find(option=>option[0]===target)[1]),
  ].filter(Boolean).join('，');
}

function mountTaskFormOptions(prefix, normalizeLanguage = value=>value) {
  const root = document.getElementById(prefix+'-task-options');
  const details = document.createElement('details');
  const title = document.createElement('summary');
  details.append(title);
  function field(name, control) {
    const label = document.createElement('label');
    label.className = 'field';
    label.append(name, control);
    return label;
  }
  function select(choices) {
    const control = document.createElement('select');
    for (const [value, label] of choices) control.add(new Option(label,value));
    return control;
  }
  const count = document.createElement('input');
  Object.assign(count,{type:'number', min:1, max:5, step:1, id:prefix+'-worker-count', placeholder:'默认 1 人'});
  const languages = document.createElement('textarea');
  Object.assign(languages,{id:prefix+'-languages', rows:2, className:'short-textarea', placeholder:'每行一种，例如上海话'});
  const qualifications = document.createElement('textarea');
  Object.assign(qualifications,{id:prefix+'-qualifications', rows:2, className:'short-textarea', placeholder:'每行一项，例如养老护理员证书'});
  const fields = document.createElement('div');
  fields.className = 'form-grid';
  fields.append(field('同时服务人数',count), field('护工必须会的沟通语言',languages),
                field('护工必须具备的资格',qualifications));
  const preferences = Object.entries(taskPreferenceChoices).map(([dimension, config]) => {
    const target = select([['','无要求'], ...config.options]);
    const strength = select([['SOFT','优先考虑'],['HARD','必须满足']]);
    strength.disabled = true;
    const preference = field(config.label,target);
    const condition = field(config.label+'要求程度',strength);
    fields.append(preference,condition);
    return {dimension,target,strength};
  });
  details.append(fields);
  root.replaceChildren(details);

  const lines = control => control.value.split('\n').map(value=>value.trim()).filter(Boolean);
  function read() {
    return {
      worker_count:count.value ? Number(count.value) : null,
      language_requirements:[...new Set(lines(languages).map(normalizeLanguage))], professional_requirements:lines(qualifications),
      preferences:preferences.filter(item=>item.target.value).map(({dimension,target,strength})=>({
        dimension_id:dimension, target:target.value, kind:strength.value,
      })),
    };
  }
  const summary = () => describeTaskOptions(read());
  function update() {
    const text = summary();
    title.textContent = text ? '服务人数与其他要求 · '+text : '服务人数与其他要求（选填）';
    for (const {target,strength} of preferences) {
      strength.disabled = !target.value;
      if (!target.value) strength.value = 'SOFT';
    }
  }
  function fill(values) {
    count.value = values.worker_count ?? '';
    languages.value = (values.language_requirements || []).join('\n');
    qualifications.value = (values.professional_requirements || []).join('\n');
    for (const {dimension,target,strength} of preferences) {
      const choice = values.preferences?.find(item=>item.dimension_id===dimension);
      target.value = choice?.target || '';
      strength.value = choice?.kind || 'SOFT';
    }
    update();
  }
  root.addEventListener('input', update);
  root.addEventListener('change', update);
  details.addEventListener('invalid', ()=>details.open = true, true);
  update();
  return {read,fill,summary};
}
