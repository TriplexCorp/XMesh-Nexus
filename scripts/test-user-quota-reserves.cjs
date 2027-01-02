'use strict';
const assert=require('node:assert/strict');

// Run inside the real disposable admin drawer. Only the read-only reserve
// response is simulated, so we can exercise nonzero holds with V2 disabled.
module.exports=async function checkReserves(page,user,node,screenshot){
  const path='**/api/v1/users/'+user.id+'/quota-v2/revocation';
  const base={
    protocol:'v2',userId:user.id,canRefundNow:false,expirationRefundsBudget:false,
    finalMeterVerified:false,canResetNow:false,heldBytes:0,historicalHeldBytes:0,nodes:[]
  };
  const lease={
    nodeId:node.id,heldBytes:1500000000,ceilingBytes:2000000000,acknowledgedBytes:500000000,
    conservativeBurnFloorBytes:0,conservativeBurned:false,expired:true,nodeConfirmed:true,
    stopApplied:true,awaitingFinalMeter:true,stopProofBelowSettledUsage:true,
    finalMeterVerified:false,canRefundNow:false,refundedBytes:0
  };
  const active={...base,epoch:'test-epoch',state:'awaiting_historical',
    heldBytes:2000000000,historicalHeldBytes:500000000,nodes:[lease]};
  let response=active;
  const methods=[];
  const route=async r=>{
    methods.push(r.request().method());
    await r.fulfill({json:response});
  };
  const previous=await page.evaluate(()=>[XMeshI18n.getLanguage(),document.documentElement.dataset.theme]);
  await page.route(path,route);
  try{
    await page.locator('tr[data-id="'+user.id+'"]').click();
    assert.equal(methods.length,0);
    await page.locator('[data-user-editor-tab=traffic]').click();
    const card=page.locator('#dlg [data-user-reserves]');
    const refresh=page.locator('#dlg .user-stats-refresh');
    await card.locator('summary').click();
    assert.equal(await card.locator('.qr-name').textContent(),node.name);
    assert.deepEqual(await card.locator('.qr-summary strong').evaluateAll(all=>all.map(x=>Number(x.dataset.bytes))),
      [2000000000,1500000000,500000000]);
    for(const [lang,theme,width,height] of [['ru','dark',1440,900],['en','light',390,844]]){
      await page.setViewportSize({width,height});
      await page.evaluate(([language,theme])=>{
        document.documentElement.dataset.theme=theme;
        XMeshI18n.setLanguage(language);
      },[lang,theme]);
      await card.scrollIntoViewIfNeeded();
      const text=await card.innerText();
      assert.match(text,lang==='ru'?/Сброс заблокирован/:/Reset blocked/);
      assert.match(text,lang==='ru'?/Срок резерва истёк/:/Reservation expired/);
      assert.equal(await card.locator('.qr-name').textContent(),node.name);
      if(lang==='en')assert.doesNotMatch(text.replace(node.name,''),/[а-яё]/i);
      assert(await card.evaluate(el=>el.clientWidth>0&&el.scrollWidth<=el.clientWidth+1));
      await screenshot(page,'quota-reserves-'+lang);
    }
    const input=page.locator('[data-node-quota-row="'+node.id+'"] [data-node-quota-limit]');
    await input.fill('17');
    response={...active,userId:user.id+1};
    await refresh.click();
    await card.getByText(/Could not verify reservations/).waitFor();
    assert.equal(await card.locator('strong').count(),0);
    response={...base,state:'awaiting_historical',heldBytes:10,historicalHeldBytes:10};
    await refresh.click();
    await card.locator('.qr-past [data-bytes="10"]').waitFor();
    assert.equal(await card.locator('details').count(),0);
    response={...active,heldBytes:10};
    await refresh.click();
    await card.getByText(/Could not verify reservations/).waitFor();
    response={...base,epoch:'test-epoch',state:'drained',canResetNow:true};
    await refresh.click();
    await card.getByText(/Reset is available/).waitFor();
    assert.equal(await input.inputValue(),'17');
    assert.deepEqual(methods,Array(5).fill('GET'));
  }finally{
    await page.unroute(path,route);
    await page.evaluate(([lang,theme])=>{
      document.querySelector('#dlg')?.close();
      document.documentElement.dataset.theme=theme;
      XMeshI18n.setLanguage(lang);
    },previous);
    await page.setViewportSize({width:1440,height:900});
  }
};
