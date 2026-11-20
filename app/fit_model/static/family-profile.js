'use strict';
window.CareFamilyProfile=(()=>{
  const fields={elder_name:'elder',contact_name:'contact',phone:'phone',submitted_by:'source',relationship:'relationship',location:'location'};
  const get=(prefix,key)=>document.getElementById(prefix+key);
  function relation(prefix){
    const family=get(prefix,'source').value==='FAMILY';
    get(prefix,'relation-label').hidden=!family;get(prefix,'relationship').required=family;
  }
  function toggle(prefix,enabled){
    get(prefix,'fields').hidden=!enabled;get(prefix,'fields').disabled=!enabled;
    get(prefix,'source').onchange=()=>relation(prefix);relation(prefix);
  }
  function read(prefix){return Object.fromEntries(Object.entries(fields).map(([key,id])=>[key,get(prefix,id).value.trim()]));}
  function fill(prefix,data={}){
    for(const [key,id] of Object.entries(fields))get(prefix,id).value=data[key]||(key==='submitted_by'?'SELF':'');
    relation(prefix);
  }
  return Object.freeze({toggle,read,fill});
})();
