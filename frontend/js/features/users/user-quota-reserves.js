'use strict';
// Advisory only. A reservation review never submits or resets the user draft.
window.XMeshQuotaReserves=(()=>{
  const requests=new WeakMap();
  const amount=n=>Number.isSafeInteger(n)&&n>=0;
  function consistentHistory(data){
    // During a rolling upgrade the old API only exposes the aggregate.
    if(data.historicalNodes===undefined)return true;
    if(!Array.isArray(data.historicalNodes))return false;
    const seen=new Set();
    let total=0;
    for(const node of data.historicalNodes){
      if(!node||!amount(node.nodeId)||!node.nodeId||seen.has(node.nodeId)||
        !amount(node.periodCount)||!node.periodCount||!amount(node.heldBytes)||
        node.heldBytes<node.periodCount)return false;
      seen.add(node.nodeId);
      total+=node.heldBytes;
    }
    return total===data.historicalHeldBytes;
  }
  function consistent(data,id){
    if(data?.protocol!=='v2'||data.userId!==id||!Array.isArray(data.nodes)||
      !amount(data.heldBytes)||!amount(data.historicalHeldBytes)||
      data.canRefundNow!==false||data.expirationRefundsBudget!==false||
      data.finalMeterVerified!==false||typeof data.canResetNow!=='boolean'||!consistentHistory(data))return false;
    let total=data.historicalHeldBytes;
    for(const node of data.nodes){
      if(!node||!amount(node.nodeId)||!node.nodeId||!amount(node.heldBytes)||
        !amount(node.acknowledgedBytes)||!amount(node.ceilingBytes)||!amount(node.conservativeBurnFloorBytes)||
        node.heldBytes!==node.ceilingBytes-Math.max(node.acknowledgedBytes,node.conservativeBurnFloorBytes)||
        ![node.stopApplied,node.nodeConfirmed,node.expired,node.stopProofBelowSettledUsage,
          node.awaitingFinalMeter,node.conservativeBurned].every(flag=>typeof flag==='boolean')||
        node.awaitingFinalMeter!==(node.stopApplied&&node.heldBytes>0)||
        node.canRefundNow!==false||node.finalMeterVerified!==false||node.refundedBytes!==0)return false;
      total+=node.heldBytes;
    }
    const state=data.historicalHeldBytes?'awaiting_historical':total?'awaiting_nodes':
      data.epoch?'drained':'inactive';
    return total===data.heldBytes&&data.state===state&&data.canResetNow===(state==='drained')&&
      (Boolean(data.epoch)||data.nodes.length===0);
  }
  function element(tag,cls,text){
    const el=document.createElement(tag);
    el.className=cls;
    if(text!==undefined)el.textContent=text;
    return el;
  }
  function formatBytes(value){
    const n=Number(value.dataset.bytes);
    const locale=window.XMeshI18n.getLocale();
    const scale=[1,1e3,1e6,1e9,1e12,1e15];
    const unit=['byte','kilobyte','megabyte','gigabyte','terabyte','petabyte'];
    const i=scale.findLastIndex(value=>n>=value);
    const idx=Math.max(0,i);
    value.textContent=(n/scale[idx]).toLocaleString(locale,{
      style:'unit',unit:unit[idx],unitDisplay:'short',maximumFractionDigits:2
    });
    value.title=n.toLocaleString(locale,{style:'unit',unit:'byte',unitDisplay:'long'});
  }
  document.addEventListener('xmesh:locale-changed',()=>{
    document.querySelectorAll('[data-user-reserves] [data-bytes]').forEach(formatBytes);
  });
  function bytes(n){
    const value=element('strong','qr-amount');
    value.dataset.bytes=String(n);
    formatBytes(value);
    return value;
  }
  function line(label,n,cls){
    const row=element('div',cls);
    row.append(element('span','',label),bytes(n));
    return row;
  }
  function identity(node,names){
    const info=element('div','qr-info');
    const name=element('b','qr-name',names.get(node.nodeId)||'#'+node.nodeId);
    name.translate=false;
    info.append(name);
    if(names.has(node.nodeId))info.append(element('small','','#'+node.nodeId));
    return info;
  }
  function lease(node,names){
    const row=element('li','qr-lease');
    const status=element('div','qr-status');
    const state=node.conservativeBurned?'Резерв списан полностью':
      node.awaitingFinalMeter?'Ожидается итоговый счётчик':
      node.stopApplied?'Остановка подтверждена':
      node.revocationRequestId?'Отзыв запрошен':
      !node.nodeConfirmed?'Ожидается подтверждение ноды':
      node.heldBytes?'Резерв на ноде':'Нет резерва';
    status.append(element('span','',state));
    if(node.expired&&node.heldBytes)status.append(element('span','qr-alert','Срок резерва истёк'));
    if(node.stopProofBelowSettledUsage)status.append(element('span','qr-alert','Расход при остановке не подтверждён полностью'));
    row.append(identity(node,names),status,bytes(node.heldBytes));
    return row;
  }
  function historyRow(node,names,total){
    const row=element('li','qr-lease qr-history-row');
    const periods=element('div','qr-periods');
    periods.append(element('span','','Периодов с резервом'),element('b','',node.periodCount));
    const share=element('div','qr-share');
    share.setAttribute('aria-hidden','true');
    const fill=element('div','');
    fill.style.width=(100*node.heldBytes/total)+'%';
    share.append(fill);
    row.append(identity(node,names),periods,share,bytes(node.heldBytes));
    return row;
  }
  function group(kind,label,rows,open){
    const details=element('details','qr-details qr-'+kind);
    const toggle=element('summary','');
    toggle.append(element('span','',label),element('small','',rows.length));
    const list=element('ul','qr-list');
    for(const row of rows)list.append(row);
    details.append(toggle,list);
    details.open=open;
    return details;
  }
  function render(root,data,names,expanded){
    root.dataset.state=data.state;
    const heading=element('div','qr-heading');
    heading.append(element('h3','','Резервы трафика'));
    if(!data.heldBytes){
      heading.append(element('span','qr-empty',data.canResetNow?
        'Резервов нет. Сброс доступен.':'У пользователя нет активной квоты V2.'));
      root.replaceChildren(heading);
      return;
    }
    heading.append(element('span','qr-lock','Сброс заблокирован'));
    const current=data.heldBytes-data.historicalHeldBytes;
    const summary=element('div','qr-summary');
    summary.append(line('Всего в резерве',data.heldBytes,'qr-total'),
      line('Текущий период',current,'qr-current'),
      line('Прошлые периоды',data.historicalHeldBytes,'qr-past'));
    const bar=element('div','qr-bar');
    bar.setAttribute('aria-hidden','true');
    const fill=element('div','');
    fill.style.width=(100*current/data.heldBytes)+'%';
    bar.append(fill);
    const history=data.historicalNodes;
    let message='После истечения срока или остановки ноды резерв сохраняется до сверки расхода.';
    if(data.historicalHeldBytes)message=history?
      'Перед сбросом сверьте расход за прошлые периоды на указанных нодах.':
      'Сброс требует сверки расхода за прошлые периоды. В списке показаны только текущие резервы.';
    root.replaceChildren(heading,summary,bar,element('p','qr-note',message));
    const held=data.nodes.filter(n=>n.heldBytes>0).sort((a,b)=>b.heldBytes-a.heldBytes);
    if(held.length)root.append(group('active',history?.length?'Текущие резервы по нодам':'Резервы по нодам',
      held.map(node=>lease(node,names)),expanded.active));
    if(history?.length)root.append(group('history','Резервы прошлых периодов',
      history.map(node=>historyRow(node,names,data.historicalHeldBytes)),expanded.history??!held.length));
  }
  function syncResetAction(root,data){
    const canvas=root.closest('.user-canvas');
    const reset=canvas?.querySelector('.user-usage-line [data-a="rst"]');
    if(!reset||Number(reset.dataset.u)!==data.userId||reset.disabled)return;
    let review=canvas.querySelector('[data-review-reserves]');
    if(!data.heldBytes){
      if(review){
        review.remove();
        reset.hidden=false;
      }
      return;
    }
    if(review)return;
    // Keep the original confirmation button intact. A failed refresh must
    // not turn a previous hold into an apparent all-clear.
    review=element('button','user-action-text qr-review');
    review.type='button';
    review.dataset.reviewReserves='';
    review.setAttribute('aria-controls','user-panel-traffic');
    review.title='Сброс заблокирован. Проверить резервы трафика';
    review.innerHTML=ic('lock');
    review.append(element('span','','Проверить резервы'));
    review.addEventListener('click',()=>{
      if(!sessionUser||viewerMode())return;
      // Switching tabs refreshes the snapshot. Never carry a review click
      // over to the reset confirmation, even when the last hold has cleared.
      for(const group of root.querySelectorAll('details'))group.open=true;
      window.XMeshUserTabs.select(canvas,'traffic');
      root.focus({preventScroll:true});
      root.scrollIntoView({block:'start',inline:'nearest'});
    });
    reset.hidden=true;
    reset.after(review);
  }
  async function load(root,id,request,names){
    const previous=requests.get(root);
    previous?.controller.abort();
    const expanded=previous?.expanded??{
      active:root.querySelector('.qr-active')?.open??false,
      history:root.querySelector('.qr-history')?.open
    };
    const controller=new AbortController();
    const ticket={controller,expanded};
    requests.set(root,ticket);
    const timer=setTimeout(()=>controller.abort(),12000);
    root.dataset.state='loading';
    root.textContent='Проверяем резервы трафика…';
    try{
      const data=await request('/api/v1/users/'+id+'/quota-v2/revocation',{method:'GET',signal:controller.signal});
      if(!root.isConnected||requests.get(root)!==ticket)return;
      if(!consistent(data,id))throw Error('Invalid quota snapshot');
      render(root,data,names,expanded);
      syncResetAction(root,data);
    }catch(error){
      if(!root.isConnected||requests.get(root)!==ticket)return;
      root.dataset.state='error';
      root.textContent=error?.status===403?'Недостаточно прав для просмотра резервов.':
        'Не удалось проверить резервы. Обновите статистику, чтобы повторить запрос.';
    }finally{
      clearTimeout(timer);
      if(requests.get(root)===ticket)requests.delete(root);
    }
  }
  function show(canvas,request,nodes){
    const editor=canvas.querySelector('[data-user-node-quotas]');
    const refresh=canvas.querySelector('[data-user-traffic-refresh]');
    const id=Number(refresh?.dataset.userTrafficRefresh);
    if(!editor||!amount(id)||!id)return;
    let root=canvas.querySelector('[data-user-reserves]');
    if(!root){
      root=element('section','quota-reserves');
      root.dataset.userReserves=String(id);
      root.tabIndex=-1;
      root.setAttribute('role','status');
      root.setAttribute('aria-live','polite');
      editor.before(root);
      refresh.addEventListener('click',()=>{
        if(sessionUser&&!viewerMode())show(canvas,request,nodes);
      });
    }
    const names=new Map(nodes.filter(n=>n.name).map(n=>[Number(n.id),n.name]));
    void load(root,id,request,names);
  }
  return Object.freeze({show});
})();
