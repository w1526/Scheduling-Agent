'use strict';

const mapModeLabels={walking:'步行',cycling:'骑行',driving:'驾车'};
let travelMap=null,mapRouteLayer=null,mapEstimate=null,mapEstimateSignature='';
const mapMarkers={};
let selectedScheduleTravelMode=null;
function pointFor(which){
  const lonText=$('map-'+which+'-lon').value.trim(),latText=$('map-'+which+'-lat').value.trim();
  if(!lonText||!latText)return null;
  const lon=Number(lonText),lat=Number(latText);
  return Number.isFinite(lon)&&Number.isFinite(lat)&&Math.abs(lon)<=180&&Math.abs(lat)<=90?{lon,lat}:null;
}
function mapSignature(){return JSON.stringify({from:value('travel-from'),to:value('travel-to'),origin:pointFor('from'),destination:pointFor('to'),mode:value('map-mode'),roundtrip:checked('map-roundtrip')});}
function updateMapAvailability(){
  $('map-calculate').disabled=busy||!value('travel-from')||!value('travel-to')||value('travel-from')===value('travel-to')||!pointFor('from')||!pointFor('to');
  $('map-save').disabled=busy||!mapEstimate||!checked('map-verified')||mapEstimateSignature!==mapSignature();
  for(const which of ['from','to']){const button=$('map-'+which+'-save-point');if(button)button.disabled=busy||!pointFor(which)||!value(which==='from'?'travel-from':'travel-to');}
}
function clearMapEstimate(){
  mapEstimate=null;mapEstimateSignature='';$('map-estimate').hidden=true;$('map-verified').checked=false;
  if(mapRouteLayer){mapRouteLayer.remove();mapRouteLayer=null;}
  updateMapAvailability();
}
function drawMapPoints(fit=false){
  if(!travelMap)return;
  const points=[];
  for(const which of ['from','to']){
    if(mapMarkers[which]){mapMarkers[which].remove();delete mapMarkers[which];}
    const point=pointFor(which);if(!point)continue;
    points.push([point.lat,point.lon]);
    const marker=L.circleMarker([point.lat,point.lon],{radius:9,color:'#fff',weight:3,fillColor:which==='from'?'#486a9b':'#bd7838',fillOpacity:1}).addTo(travelMap);
    marker.bindTooltip(node('span',(which==='from'?'出发：':'到达：')+value(which==='from'?'travel-from':'travel-to')));mapMarkers[which]=marker;
  }
  if(fit&&points.length>1)travelMap.fitBounds(points,{padding:[45,45],maxZoom:17});
  else if(fit&&points.length)travelMap.setView(points[0],17);
}
function setMapPoint(which,point,label){
  $('map-'+which+'-lon').value=point.lon;$('map-'+which+'-lat').value=point.lat;
  $('map-'+which+'-selected').textContent=label||`已选位置：${point.lon.toFixed(6)}, ${point.lat.toFixed(6)}`;
  $('map-'+which+'-selected').classList.add('has-point');
  clearMapEstimate();drawMapPoints(true);
}
function restoreMapEndpoint(which){
  const label=value(which==='from'?'travel-from':'travel-to');
  $('map-search-'+which).value=label;$('map-'+which+'-results').replaceChildren();
  $('map-'+which+'-lon').value='';$('map-'+which+'-lat').value='';
  $('map-'+which+'-selected').textContent='尚未选择地图位置';$('map-'+which+'-selected').classList.remove('has-point');
  const key=state.snapshot?.map_location_aliases?.[label]||label;
  const saved=state.snapshot?.map_locations?.[key];
  if(saved)setMapPoint(which,saved,'已保存的地图位置，可在地图上调整');else{clearMapEstimate();drawMapPoints();}
}
function drawMapRoute(){
  if(!travelMap||!mapEstimate)return;
  if(mapRouteLayer)mapRouteLayer.remove();
  const forward=mapEstimate.routes[0];
  mapRouteLayer=L.geoJSON(forward.geometry,{style:{color:'#486a9b',weight:5,opacity:.85}}).addTo(travelMap);
  travelMap.fitBounds(mapRouteLayer.getBounds(),{padding:[35,35],maxZoom:17});drawMapPoints();
}
function openTravelMap(){
  $('map-canvas-panel').hidden=false;
  if(!travelMap){
    travelMap=L.map('travel-map',{scrollWheelZoom:false}).setView([31.23,121.47],12);
    L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,attribution:'© <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap contributors</a>'}).addTo(travelMap);
    travelMap.on('click',e=>setMapPoint(document.querySelector('input[name="map-pick"]:checked').value,{lon:Number(e.latlng.lng.toFixed(7)),lat:Number(e.latlng.lat.toFixed(7))}));
  }
  travelMap.invalidateSize();drawMapPoints(true);drawMapRoute();
}
async function runMapAction(fn,trigger,success){
  try{return await action(fn,trigger,success);}finally{updateMapAvailability();}
}
for(const which of ['from','to']){
  const savePoint=node('button','保存此定位','btn btn-secondary map-save-point');savePoint.id='map-'+which+'-save-point';savePoint.type='button';savePoint.disabled=true;
  $('map-'+which+'-selected').after(savePoint);
  savePoint.onclick=e=>runMapAction(async()=>{
    const point=pointFor(which),location=value(which==='from'?'travel-from':'travel-to');
    if(!point||!location)throw Error('请先选择正确的地图位置。');
    await api('/maps/location',{request_id:uid(),expected_revision:state.revision,location,point,confirmed:true});clearMapEstimate();await refresh();
  },e.currentTarget,'操作完成，位置校正已保存。下次生成排班时自动计算通勤。');
  $(which==='from'?'travel-from':'travel-to').addEventListener('input',()=>restoreMapEndpoint(which));
  for(const axis of ['lon','lat'])$('map-'+which+'-'+axis).addEventListener('input',()=>{
    const point=pointFor(which);$('map-'+which+'-selected').textContent=point?`已填坐标：${point.lon}, ${point.lat}`:'请填写完整且有效的经纬度';
    $('map-'+which+'-selected').classList.toggle('has-point',Boolean(point));clearMapEstimate();drawMapPoints();
  });
  $('map-search-'+which+'-button').onclick=e=>runMapAction(async()=>{
    const query=value('map-search-'+which);if(!query)throw Error('请先填写需要查找的地点名称。');
    const other=pointFor(which==='from'?'to':'from');
    const result=await api('/maps/search',{query,...(other?{bias:other}:{})});
    if(value('map-search-'+which)!==query)return;
    const box=$('map-'+which+'-results');box.replaceChildren();
    if(!result.results.length)box.append(node('p','没有找到精确地点。请改用附近地标或简短名称搜索，也可以在地图上点选实际入口。'));
    for(const candidate of result.results){const button=node('button',candidate.label);button.type='button';button.onclick=()=>{setMapPoint(which,candidate,candidate.label);box.replaceChildren();};box.append(button);}
  },e.currentTarget,'操作完成，请选择正确的地图地点。');
  $('map-search-'+which).addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();$('map-search-'+which+'-button').click();}});
}
$('map-toggle').onclick=e=>runMapAction(async()=>openTravelMap(),e.currentTarget,'');
for(const id of ['map-mode','map-roundtrip'])$(id).addEventListener('change',clearMapEstimate);
$('map-verified').onchange=updateMapAvailability;
$('map-calculate').onclick=e=>runMapAction(async()=>{
  const signature=mapSignature(),origin=pointFor('from'),destination=pointFor('to');
  if(!origin||!destination)throw Error('请先选好两个地图位置。');
  clearMapEstimate();
  const result=await api('/maps/route',{from:value('travel-from'),to:value('travel-to'),origin,destination,mode:value('map-mode'),roundtrip:checked('map-roundtrip'),expected_revision:state.revision});
  if(signature!==mapSignature())throw Error('地点或出行方式已变化，请重新计算路线。');
  mapEstimate=result;mapEstimateSignature=signature;$('map-estimate-details').replaceChildren();
  for(const route of result.routes){
    const row=node('div',undefined,'map-route-result'),description=node('div'),minutes=node('b',String(route.minutes));
    minutes.append(node('span','分钟'));
    description.append(node('strong',route.source+' → '+route.target),node('small',`${mapModeLabels[route.mode]} · ${(route.distance_meters/1000).toFixed(2)} 公里 · OSRM 道路估算${route.cached?'（本地缓存）':''}`));
    row.append(description,minutes);$('map-estimate-details').append(row);
  }
  $('map-estimate').hidden=false;drawMapRoute();
},e.currentTarget,'操作完成，地图通勤时间已算出。请核对后保存。');
$('map-save').onclick=e=>runMapAction(async()=>{
  if(!mapEstimate||mapEstimateSignature!==mapSignature())throw Error('地点或出行方式已变化，请重新计算。');
  if(!checked('map-verified'))throw Error('请先核对地图位置与估算结果。');
  await api('/maps/apply',{request_id:uid(),expected_revision:state.revision,estimate_id:mapEstimate.estimate_id,verified:true});
  clearMapEstimate();await refresh();
},e.currentTarget,'操作完成，地图通勤资料已保存。请重新生成排班建议。');
function renderAutomaticTravel(){
  if(selectedScheduleTravelMode===null){$('schedule-travel-mode').value=state.snapshot?.map_settings?.mode||'cycling';}
  const report=state.auto_travel_report;
  for(const id of ['automatic-travel-results','schedule-travel-summary']){
    const box=$(id);box.replaceChildren();
    if(!report||report.revision!==state.revision){box.append(node('p','生成排班时自动检查通勤；已保存的资料会直接复用。','helper-text'));continue;}
    const summary=node('div',undefined,'auto-travel-result-summary');summary.append(node('strong',`已自动计算 ${report.calculated} 条通勤 · 复用 ${report.reused} 条已有通勤`),node('small','按'+(mapModeLabels[report.mode]||report.mode)+'计算，往返及任务间路线分别处理。'));box.append(summary);
    if(report.issues.length){
      box.append(node('p',`有 ${report.issues.length} 项地点或路线问题需要处理，其他已算出的通勤继续使用。`,'helper-text'));
      for(const issue of report.issues.slice(0,20)){
        const item=node('div',undefined,'auto-travel-issue');item.append(node('span',(issue.location||[issue.source,issue.target].filter(Boolean).join(' → '))+ '：'+issue.reason));
        if(issue.location || (issue.source&&issue.target))item.append(
          travelIssueLink(issue,issue.kind==='LOCATION'?'校正地址':'前往补充通勤'));
        box.append(item);
      }
    }
  }
}
$('schedule-travel-mode').onchange=()=>{selectedScheduleTravelMode=$('schedule-travel-mode').value;};
let appliedTravelTarget;
function applyTravelTarget(){
  const onTravel=navigation.currentPage==='review'&&navigation.currentSection==='travel';
  const target=onTravel ? location.search : '';
  if(!connected||appliedTravelTarget===target)return;
  appliedTravelTarget=target;
  if(!onTravel)return;
  const params=new URLSearchParams(target), focusLocation=params.get('location');
  const from=params.get('from')||'', to=params.get('to')||(!from?focusLocation||'':'');
  const back=$('travel-return-to-review');
  back.replaceChildren();
  const submission=params.get('submission');
  back.hidden=!submission;
  if(submission)back.append(routeLink('review-detail','返回原申请重新自动排班','text-link',undefined,{submission}));
  if(!from&&!to)return;
  $('map-correction-tools').open=true;
  $('travel-from').value=from;
  $('travel-to').value=to;
  restoreMapEndpoint('from');restoreMapEndpoint('to');
  const which=focusLocation===from||!to?'from':'to';
  document.querySelector(`input[name="map-pick"][value="${which}"]`).checked=true;
  $('map-correction-tools').scrollIntoView({block:'start'});
  $('map-search-'+which).focus({preventScroll:true});
}
document.addEventListener('workbench:state',()=>{
  if(mapEstimate&&mapEstimate.revision!==state.revision)clearMapEstimate();
  updateMapAvailability();renderAutomaticTravel();
  applyTravelTarget();
});
document.addEventListener('workbench:navigate',applyTravelTarget);
updateMapAvailability();renderAutomaticTravel();
