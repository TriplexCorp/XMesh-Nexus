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
  const history=[
    {nodeId:node.id,heldBytes:375000000,periodCount:3},
    {nodeId:900000001,heldBytes:125000000,periodCount:1}
  ];
  const active={...base,epoch:'test-epoch',state:'awaiting_historical',historicalNodes:history,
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
    const reset=page.locator('#dlg .user-usage-line [data-a="rst"]');
    const review=page.locator('#dlg [data-review-reserves]');
    assert(await reset.isVisible());
    assert.equal(methods.length,0);
    await page.locator('[data-user-editor-tab=traffic]').click();
    const card=page.locator('#dlg [data-user-reserves]');
    const refresh=page.locator('#dlg .user-stats-refresh');
    await card.locator('.qr-active summary').click();
    await card.locator('.qr-history summary').click();
    const previousRows=card.locator('.qr-history-row');
    assert.deepEqual(await previousRows.locator('.qr-name').allTextContents(),[node.name,'#900000001']);
    assert.deepEqual(await previousRows.locator('.qr-periods b').allTextContents(),['3','1']);
    assert.deepEqual(await previousRows.locator('.qr-amount').evaluateAll(all=>all.map(x=>Number(x.dataset.bytes))),
      [375000000,125000000]);
    assert.equal(await card.locator('.qr-active .qr-name').textContent(),node.name);
    assert.deepEqual(await card.locator('.qr-summary strong').evaluateAll(all=>all.map(x=>Number(x.dataset.bytes))),
      [2000000000,1500000000,500000000]);
    for(const [lang,theme,width,height] of [['ru','dark',1440,900],['en','light',390,844]]){
      await page.setViewportSize({width,height});
      await page.evaluate(([language,theme])=>{
        document.documentElement.dataset.theme=theme;
        XMeshI18n.setLanguage(language);
      },[lang,theme]);
      await card.scrollIntoViewIfNeeded();
      assert(await reset.isHidden());
      assert.equal(await review.innerText(),lang==='ru'?'Проверить резервы':'Check reservations');
      assert.match(await review.getAttribute('title'),lang==='ru'?/Сброс заблокирован/:/Reset blocked/);
      const text=await card.innerText();
      assert.match(text,lang==='ru'?/Сброс заблокирован/:/Reset blocked/);
      assert.match(text,lang==='ru'?/Срок резерва истёк/:/Reservation expired/);
      assert.equal(await card.locator('.qr-active .qr-name').textContent(),node.name);
      assert.match(text,lang==='ru'?/Периодов с резервом/:/Periods with reservations/);
      if(lang==='en')assert.doesNotMatch(text.replaceAll(node.name,''),/[а-яё]/i);
      assert(await card.evaluate(el=>el.clientWidth>0&&el.scrollWidth<=el.clientWidth+1));
      await screenshot(page,'quota-reserves-'+lang);
    }
    const input=page.locator('[data-node-quota-row="'+node.id+'"] [data-node-quota-limit]');
    await input.fill('17');
    await card.locator('.qr-active summary').click();
    await card.locator('.qr-history summary').click();
    await page.locator('[data-user-editor-tab=ov]').click();
    assert(await card.isHidden());
    await review.press('Enter');
    await card.locator('.qr-history[open] summary').waitFor();
    assert.equal(await card.locator('details[open]').count(),2);
    assert(await card.evaluate(el=>el===document.activeElement));
    const selected=page.locator('#dlg [data-user-editor-tab=traffic][aria-selected=true]');
    assert(await selected.evaluate(el=>{
      const tab=el.getBoundingClientRect(),strip=el.parentElement.getBoundingClientRect();
      return tab.left>=strip.left-1&&tab.right<=strip.right+1;
    }));
    assert.equal(await page.locator('#dlg [data-cf]').count(),0);
    assert.equal(await input.inputValue(),'17');
    await previousRows.last().scrollIntoViewIfNeeded();
    await screenshot(page,'quota-history-mobile-en');
    response={...active,historicalNodes:[{...history[0],periodCount:2},{...history[1]}]};
    await refresh.click();
    await previousRows.first().locator('.qr-periods b').filter({hasText:/^2$/}).waitFor();
    assert.equal(await card.locator('details[open]').count(),2);
    response={...active,userId:user.id+1};
    await refresh.click();
    await card.getByText(/Could not verify reservations/).waitFor();
    assert.equal(await card.locator('strong').count(),0);
    assert(await reset.isHidden());
    assert(await review.isVisible());
    response={...base,state:'awaiting_historical',heldBytes:10,historicalHeldBytes:10};
    await refresh.click();
    await card.locator('.qr-past [data-bytes="10"]').waitFor();
    assert.equal(await card.locator('details').count(),0);
    // A prior API version can omit history. A present breakdown must reconcile exactly.
    await card.getByText(/Only current reservations are listed/).waitFor();
    const invalid=[
      null,[],[history[0]],[{...history[0],nodeId:history[1].nodeId},history[1]],
      [{...history[0],periodCount:0},history[1]],[{...history[0],heldBytes:2**53},history[1]]
    ];
    for(const historicalNodes of invalid){
      response={...active,historicalNodes};
      await refresh.click();
      await card.getByText(/Could not verify reservations/).waitFor();
      assert.equal(await card.locator('details').count(),0);
    }
    response={...base,state:'awaiting_historical',heldBytes:500000000,
      historicalHeldBytes:500000000,historicalNodes:history};
    await refresh.click();
    await previousRows.first().getByText(/Periods with reservations/).waitFor();
    assert.equal(await card.locator('.qr-active').count(),0);
    assert.equal(await card.locator('.qr-history[open]').count(),1);
    response={...active,heldBytes:10};
    await refresh.click();
    await card.getByText(/Could not verify reservations/).waitFor();
    response={...base,epoch:'test-epoch',state:'drained',canResetNow:true};
    await review.click();
    await card.getByText(/Reset is available/).waitFor();
    assert.equal(await page.locator('#dlg [data-cf]').count(),0);
    assert(await reset.isVisible());
    assert.equal(await review.count(),0);
    assert.equal(await input.inputValue(),'17');
    assert.deepEqual(methods,Array(8+invalid.length).fill('GET'));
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
