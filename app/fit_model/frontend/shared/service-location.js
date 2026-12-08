'use strict';

function mountServiceLocation({host,input,address=()=>input.value.trim(),lookup,onChange=()=>{},showSaved=false}){
  const make=(tag,text)=>{
    const element=document.createElement(tag);
    if(text)element.textContent=text;
    return element;
  };
  const button=text=>Object.assign(make('button',text),{type:'button',className:'btn btn-secondary'});
  const detail=make('details'),status=make('p'),query=make('input'),options=make('div');
  const search=button('查找地点'),saved=button('选择常用地点'),pin=button('在地图上点入口');
  const mapBox=make('div'),usePin=button('使用这个入口');
  let selection=null,map=null,marker=null,point=null,generation=0;
  status.setAttribute('aria-live','polite');
  query.type='search';
  query.maxLength=300;
  query.placeholder='默认查服务地址，也可改用楼名或门牌号';
  query.setAttribute('aria-label','地点搜索关键词');
  options.className='service-location-options';mapBox.className='service-location-map';mapBox.hidden=true;usePin.hidden=true;
  const controls=make('div');controls.className='service-location-actions';
  controls.append(query,search,pin);if(showSaved)controls.append(saved);
  detail.append(make('summary','确认服务入口（可选）'),controls,options,mapBox,usePin);
  host.className='service-location';host.append(status,detail);
  const describe=()=>{status.textContent=selection
    ? '已选服务入口 · '+(selection.label||selection.address)
    : '可以先填写地址。入口也可由站点在审核时核对。';};
  function setSelection(value){
    selection=value?.address===address()?value:null;
    describe();
  }
  function choose(candidate,replaceAddress=false){
    if(input&&candidate.saved_location&&(replaceAddress||!address()))input.value=candidate.label;
    const name=address();
    if(!name){status.textContent='请先填写服务地址，再确认入口。';return;}
    setSelection({address:name,confirmed:true,point:candidate.point||{lon:candidate.lon,lat:candidate.lat},
      label:candidate.label||name,saved_location:candidate.saved_location||''});
    options.replaceChildren();onChange(selection);
  }
  async function load(savedOnly){
    const name=address(),term=savedOnly?'':query.value.trim();
    if(!savedOnly&&!name){status.textContent='请先填写服务地址，或选择常用地点。';return;}
    const current=++generation;
    options.replaceChildren(make('p','正在查找地点…'));
    try{
      const result=await lookup({address:name,query:term,saved_only:savedOnly});
      if(current!==generation||address()!==name||!host.isConnected)return;
      options.replaceChildren();
      const candidates=savedOnly?result.saved:[...result.matches,...result.results];
      if(!candidates.length){
        options.append(make('p',savedOnly?'暂无已确认的常用地点。':'未找到地点。可改用楼名、门牌号搜索，或在地图上点入口。'));
      }
      for(const candidate of candidates){
        const kind=candidate.address?.osm_key==='building'?'楼栋':candidate.address?.osm_value==='bus_stop'?'公交站':'';
        const use=button('使用 '+candidate.label+(kind?'（'+kind+'）':''));
        use.onclick=()=>choose(candidate,savedOnly);
        options.append(use);
      }
      if(map&&candidates.length){
        const first=candidates[0].point||candidates[0];
        map.setView([first.lat,first.lon],17);
      }
    }catch(error){
      if(current===generation)options.replaceChildren(make('p',error.message||'地图查询未完成，可以手动选点。'));
    }
  }
  search.onclick=()=>load(false);saved.onclick=()=>load(true);
  query.addEventListener('input',event=>event.stopPropagation());
  query.addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();load(false);}});
  pin.onclick=()=>{
    if(!address()){status.textContent='请先填写服务地址，再在地图上选入口。';return;}
    mapBox.hidden=false;
    if(!map){
      const initial=selection?.point;
      map=L.map(mapBox,{scrollWheelZoom:false}).setView(initial?[initial.lat,initial.lon]:[31.23,121.47],initial?17:12);
      L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{
        maxZoom:19,attribution:'© <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap contributors</a>'
      }).addTo(map);
      map.on('click',event=>{
        point={lon:Number(event.latlng.lng.toFixed(7)),lat:Number(event.latlng.lat.toFixed(7))};
        if(marker)marker.remove();
        marker=L.circleMarker(event.latlng,{radius:8}).addTo(map);
        usePin.hidden=false;
      });
    }
    map.invalidateSize();
    if(selection?.point&&!marker){
      const {lat,lon}=selection.point;
      marker=L.circleMarker([lat,lon],{radius:8}).addTo(map);
    }
  };
  usePin.onclick=()=>{if(point)choose({point,label:'地图上确认的入口'});};
  function reset(value=null){
    generation++;query.value='';options.replaceChildren();point=null;usePin.hidden=true;
    if(marker){marker.remove();marker=null;}
    setSelection(value);
  }
  input?.addEventListener('input',()=>{if(selection?.address!==address())reset();});
  describe();
  return {reset, read:()=>selection?.address===address()?selection:null};
}
