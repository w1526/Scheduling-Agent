'use strict';
// Keep receipts across a page refresh without persisting raw request text or credentials.
window.CareAgentOperations = function ({request, base, scope, onChange}) {
  const kinds = {'/profiles':'agent_write','/sessions':'agent_write','/grant':'agent_write',
    '/draft':'agent_draft','/withdraw':'agent_draft','/messages':'agent_message','/submit':'agent_submit','/resume':null};
  const memory = new Map();
  const storageKey = () => 'care-agent-operations-'+scope();
  function pending() {
    if(memory.has(storageKey()))return memory.get(storageKey());
    let records;
    try { records=JSON.parse(sessionStorage.getItem(storageKey())||'[]'); } catch (_) { records=memory.get(storageKey())||[]; }
    if(!Array.isArray(records))return [];
    records=records.filter(record=>record&&kinds[record.path]&&typeof record.request_id==='string'&&record.request_id.length<=200&&
      typeof record.fingerprint==='string'&&/^[a-f0-9]{64}$/.test(record.fingerprint)).slice(0,20);
    memory.set(storageKey(),records);return records;
  }
  function save(records) {
    memory.set(storageKey(),records);
    try { sessionStorage.setItem(storageKey(),JSON.stringify(records)); } catch (_) { /* In-memory recovery still works. */ }
    onChange(records.length);
  }
  function forget(record) { save(pending().filter(item=>item.request_id!==record.request_id||item.path!==record.path)); }
  async function fingerprint(body) {
    const bytes=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(JSON.stringify(body)));
    return Array.from(new Uint8Array(bytes),value=>value.toString(16).padStart(2,'0')).join('');
  }
  async function receipt(record) {
    return request(base+'/operations/'+kinds[record.path]+'/'+encodeURIComponent(record.request_id));
  }
  async function materialize(result) {
    return result.session_id?request(base+'/sessions/'+encodeURIComponent(result.session_id)):{elder_id:result.elder_id};
  }
  async function write(path, body) {
    if(!kinds[path])return request(base+path,{...body,request_id:crypto.randomUUID()});
    const digest=await fingerprint(body);
    let records=pending(),operation=records.find(item=>item.path===path&&item.fingerprint===digest);
    if(operation) {
      const known=await receipt(operation);
      if(known.status==='RECORDED') { const value=await materialize(known);forget(operation);return value; }
    } else {
      if(records.length>=20)throw Error('还有多次操作结果尚未核对，请先点击“核对上次结果”。');
      operation={path,request_id:crypto.randomUUID(),fingerprint:digest};
      save([...records,operation]);
    }
    try {
      const result=await request(base+path,{...body,request_id:operation.request_id});
      forget(operation);return result;
    } catch(error) {
      try {
        const known=await receipt(operation);
        if(known.status==='RECORDED') { const result=await materialize(known);forget(operation);return result; }
        if([400,409,422].includes(error.httpStatus))forget(operation);
      } catch (_) { /* Preserve the operation for the next read-only reconciliation. */ }
      throw error;
    }
  }
  async function recover() {
    let recovered=0,lastSessionId=null,lastElderId=null;
    for(const operation of pending()) {
      try {
        const known=await receipt(operation);
        if(known.status==='RECORDED') {
          forget(operation);recovered++;
          lastSessionId=known.session_id||lastSessionId;lastElderId=known.elder_id||lastElderId;
        }
      } catch (_) { /* A missing receipt or lost access must not replay the write. */ }
    }
    onChange(pending().length);
    return {recovered,pending:pending().length,lastSessionId,lastElderId};
  }
  return {write,recover,pending};
};
