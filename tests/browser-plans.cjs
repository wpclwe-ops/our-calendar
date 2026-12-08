// Real HTTP/UI flows, synthetic accounts and a disposable SQLite database.
const {chromium}=require('playwright'),{spawn,spawnSync}=require('node:child_process');
const assert=require('node:assert/strict'),{mkdtempSync,rmSync}=require('node:fs'),{tmpdir}=require('node:os'),{join}=require('node:path');
(async()=>{
 const dir=mkdtempSync(join(tmpdir(),'calendar-plans-')),env={...process.env,DEMO_MODE:'true',DATABASE_PATH:join(dir,'calendar.db'),ARCHIVE_KEY_FILE:join(dir,'key.pem'),ARCHIVE_PUBLIC_KEYS:join(dir,'keys.json'),PORT:'8051'};
 assert.equal(spawnSync('python',['-m','scripts.demo_seed'],{env}).status,0);
 const server=spawn('python',['-m','app'],{env,stdio:['ignore','pipe','pipe']});let browser;
 try{
  await new Promise((resolve,reject)=>{server.stderr.on('data',s=>{if(String(s).includes('Uvicorn running'))resolve()});server.on('exit',c=>reject(Error('server exit '+c)))});
  browser=await chromium.launch({headless:true,...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH}:{})});
  const p=await browser.newPage({viewport:{width:390,height:844},hasTouch:true,isMobile:true,timezoneId:'Europe/Warsaw'}),errors=[];
  p.on('pageerror',e=>errors.push(e.message));await p.route('https://telegram.org/**',r=>r.abort());await p.goto('http://127.0.0.1:8051');await p.waitForSelector('.timeline');
  assert.equal(await p.locator('.plans-day').count(),0);
  assert.deepEqual(await p.locator('.bottom-nav>button').evaluateAll(nodes=>nodes.map(n=>n.dataset.tab||n.dataset.view)),['day','month','plans','settings']);
  await p.locator('.bottom-nav [data-tab=plans]').click();await p.waitForSelector('.plans-page');
  assert.equal(await p.locator('#plan-controls').isVisible(),false);
  assert.equal(await p.locator('[data-action=plan-new]').evaluate(el=>el.getBoundingClientRect().width),56);
  await p.locator('[data-action=plan-toggle-filters]').click();
  assert.equal(await p.locator('#plan-controls').isVisible(),true);
  assert.equal(await p.locator('[data-action=plan-filter][data-owner=""]').getAttribute('aria-pressed'),'true');
  await p.locator('[data-action=plan-toggle-filters]').click();

  await p.locator('[data-action=plan-new]').click();await p.waitForSelector('#plan-form');
  await p.locator('#plan-form [name=title]').fill('Private browser surprise');
  await p.locator('#plan-form [name=type]').selectOption('deadline');
  assert.equal(await p.locator('#plan-form [name=title]').inputValue(),'Private browser surprise');
  await p.locator('#plan-form [name=date]').fill('2026-12-30');await p.locator('#plan-form [name=time]').fill('12:00');
  await p.locator('#plan-form button[type=submit]').click();await p.waitForSelector('.plan-detail');
  const secret=await p.evaluate(()=>currentPlan.id);await p.locator('[data-action=plan-back]').click();await p.waitForSelector('.plans-page');
  await p.locator('.plan-check').click();await p.waitForFunction(()=>plans[0]?.completed===true);
  await p.locator('.plan-completed summary').click();assert.equal(await p.locator('.plan-check').getAttribute('aria-checked'),'true');
  await p.locator('.plan-check').click();await p.waitForFunction(()=>plans[0]?.completed===false);
  const both=await p.evaluate(async()=>api('plans','POST',{title:'Shared browser plan',owner:'both',type:'scheduled',date:'2026-12-30'}));
  await p.evaluate(async()=>{tab='calendar';page='main';view='day';selected='2026-12-30';await loadData();render()});
  for(const layout of ['list','timeline']){
   await p.evaluate(layout=>{state.me.day_layout=layout;render()},layout);assert.equal(await p.locator('.plans-day .plan-row').count(),2);
   assert.equal(await p.locator('.time-event[data-id="'+secret+'"]').count(),0);
  }
  await p.locator('.plans-day [data-plan-id="'+both.id+'"] .plan-check').click();await p.waitForFunction(id=>plans.find(v=>v.id===id)?.completed,both.id);
  for(const viewName of ['week','month']){
   await p.evaluate(async viewName=>{view=viewName;await loadData();render()},viewName);assert.equal(await p.locator('.plans-day,.plan-row').count(),0);
  }
  // Long tab navigation uses the same preview/commit path as real swipes.
  await p.evaluate(async()=>{await navigateSmoothly({type:'tab',tab:'plans'},CalendarNavigation.motion({preview:navigationPreview}))});await p.waitForSelector('.plans-page');
  assert.equal(await p.locator('.plan-row:visible').count(),2); // completed section retains its user-selected open state
  await p.evaluate(async()=>{await login('2');view='day';selected='2026-12-30';await loadData();render()});
  assert.equal(await p.locator('.plans-day .plan-row').count(),1);assert.equal(await p.locator('[data-plan-id="'+secret+'"]').count(),0);
  assert.equal(await p.evaluate(async id=>{try{await api('plans/'+id);return false}catch{return true}},secret),true);
  // Both participants see a shared completion immediately after refreshing.
  assert.equal(await p.locator('.plans-day .plan-check').getAttribute('aria-checked'),'true');
  await p.evaluate(async()=>{await login('1');tab='plans';await loadData();render()});
  await p.locator('[data-plan-id="'+secret+'"] .plan-open').click();await p.waitForSelector('.plan-detail');await p.locator('[data-action=plan-edit]').click();await p.waitForSelector('#plan-form');
  await p.locator('[name=type]').selectOption('none');assert.equal(await p.locator('[name=date],[name=time],[name=has-reminder]').count(),0);
  await p.locator('#plan-form button[type=submit]').click();await p.waitForSelector('.plan-detail');
  await p.evaluate(async()=>{page='main';tab='calendar';view='day';selected='2026-12-31';await loadData();render()});assert.equal(await p.locator('.plans-day').count(),0);
  for(const language of ['ru','en'])for(const theme of ['light','dark'])for(const width of [320,390,430,1024]){
   await p.setViewportSize({width,height:844});await p.evaluate(async({language,theme})=>{Object.assign(state.me,{language,theme});tab='plans';page='main';await loadData();render()},{language,theme});
   assert.equal(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),true);
   await p.locator('[data-action=plan-new]').click();await p.locator('[name=type]').selectOption('scheduled');
   assert.equal(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),true);await p.locator('[data-action=plan-back]').first().click();
  }
  const timed=await p.evaluate(async()=>{state=await api('settings','PATCH',{timezone:'America/Los_Angeles'});const timed=await api('plans','POST',{title:'Zoned plan',type:'deadline',date:'2026-12-30',time:'12:00',timezone:'Europe/Warsaw'});tab='plans';page='main';await loadData();render();return timed});
  const zonedText=await p.locator('[data-plan-id="'+timed.id+'"] small').textContent();assert.ok(zonedText.includes('03:00 America/Los_Angeles')&&zonedText.includes('12:00 Europe/Warsaw'));
  // A dense day keeps its plans and event cards in order in the same list scrollport.
  await p.evaluate(async()=>{
   selected='2026-12-29';tab='calendar';page='main';view='day';
   await api('events','POST',{title:'Appointment with a friend',start:selected+'T13:00',end:selected+'T14:00',timezone:tz(),owner:'both'});
   const long='A long plan title that should wrap onto several lines on a narrow phone ';
   const first=await api('plans','POST',{title:long.repeat(2)+'LongUnbrokenWord'.repeat(7),owner:'mine',type:'scheduled',date:selected,time:'10:00',timezone:tz()});
   for(let i=0;i<11;i++)await api('plans','POST',{title:['Buy groceries','Prepare the documents','Pick up the parcel'][i%3]+' '+(i+1),owner:i%2?'mine':'both',type:'scheduled',date:selected});
   await api('plans/'+first.id,'PATCH',{revision:first.revision,completed:true});
   await loadData();render();
  });
  const plansBlock=p.locator('.plans-day');
  for(const language of ['ru','en'])for(const theme of ['light','dark'])for(const width of [320,390,430]){
   await p.setViewportSize({width,height:width===320?568:844});
   await p.evaluate(({language,theme})=>{
    Object.assign(state.me,{language,theme,day_layout:'list'});render();
    $('.day-checklist').scrollTop=0;
   },{language,theme});
   assert.equal(await plansBlock.locator('.plans-day-title').textContent(),language==='ru'?'Планы на день':'Plans for the day');
   assert.equal(await plansBlock.locator('.plans-day-count').textContent(),'1/12');
   assert.equal(await plansBlock.locator('.plan-row:visible').count(),12);
   assert.equal(await plansBlock.locator('.plan-open small').textContent(),'10:00');
   assert.equal(await plansBlock.locator('.completed .plan-check').getAttribute('aria-checked'),'true');
   assert.ok(await p.evaluate(()=>{
    const scroller=$('.day-checklist'),card=$('.plans-day'),event=$('.day-task'),last=$('.plans-day .plan-row:last-child');
    return card.parentElement===scroller&&scroller.contains(event)
     &&last.getBoundingClientRect().bottom<=card.getBoundingClientRect().bottom
     &&card.getBoundingClientRect().bottom<event.getBoundingClientRect().top
     &&$$('.plans-day .plan-row').every(row=>$('strong',row).getBoundingClientRect().right<=$('.plan-owner',row).getBoundingClientRect().left)
     &&document.documentElement.scrollWidth<=innerWidth+1;
   }));
   await plansBlock.locator('summary').tap();
   assert.equal(await plansBlock.locator('.plan-row:visible').count(),0);
   await plansBlock.locator('summary').tap();
   assert.equal(await plansBlock.locator('.plan-row:visible').count(),12);
   assert.ok(await p.evaluate(()=>{
    const list=$('.day-checklist');
    const actions=$('.calendar-actions'),zone=actions.getBoundingClientRect();
    const underneath=document.elementFromPoint(innerWidth/2,zone.top+zone.height/2);
    list.scrollTop=list.scrollHeight;
    const last=$$('.day-task').at(-1).getBoundingClientRect();
    return list.contains(underneath)&&getComputedStyle(actions).backgroundColor==='rgba(0, 0, 0, 0)'
     &&list.scrollTop>0&&last.bottom<=zone.top&&list.getBoundingClientRect().bottom>zone.bottom;
   }));
   await p.evaluate(()=>{state.me.day_layout='timeline';render()});
   assert.ok(await p.evaluate(()=>{
    const plans=$('.timeline-plans'),grid=$('.timeline');
    plans.scrollTop=plans.scrollHeight;
    return plans.scrollTop>0&&grid.clientHeight>44
     &&$('.plans-day .plan-row:last-child').getBoundingClientRect().bottom<=plans.getBoundingClientRect().bottom
     &&plans.getBoundingClientRect().bottom<grid.getBoundingClientRect().top
     &&grid.getBoundingClientRect().bottom<$('.calendar-actions .fab').getBoundingClientRect().top
     &&$$('.timeline .hour').length===24;
   }));
  }
  const funnel=await p.locator('[data-action=filters] svg path').getAttribute('d');
  assert.match(funnel,/z$/i); // A closed outline replaces the three open lines.
  for(const viewName of ['day','week','month']){
   await p.evaluate(async viewName=>{view=viewName;await loadData();render()},viewName);
   const button=p.locator('[data-action=filters]');
   assert.equal(await button.locator('svg path').getAttribute('d'),funnel);
   await button.click();
   await p.locator('.filter-sheet [name=filter-status]').selectOption('done');
   await p.locator('.filter-sheet [type=submit]').click();
   await p.waitForSelector('.filter-sheet',{state:'detached'});
   assert.ok(await button.evaluate(el=>el.classList.contains('selected')));
   await button.click();
   await p.locator('.filter-sheet [data-reset]').click();
   await p.locator('.filter-sheet [type=submit]').click();
   await p.waitForSelector('.filter-sheet',{state:'detached'});
   assert.ok(await button.evaluate(el=>!el.classList.contains('selected')));
  }
  await p.evaluate(async()=>{tab='plans';await loadData();render()});
  const planFilterButton=p.locator('[data-action=plan-toggle-filters]');
  assert.equal(await planFilterButton.locator('svg path').getAttribute('d'),funnel);
  await planFilterButton.click();
  await p.locator('[data-action=plan-filter][data-owner=both]').click();
  await p.waitForSelector('[data-action=plan-filter][data-owner=both][aria-pressed=true]');
  assert.ok(await planFilterButton.evaluate(el=>el.classList.contains('selected')));
  await p.evaluate(()=>{page='touchbar';render()});
  assert.equal(await p.locator('[name=touchbar-item][value=plans]').isDisabled(),true);
  assert.equal(await p.locator('.touchbar-row[data-item=plans] .touchbar-handle').count(),0);
  assert.deepEqual(errors,[]);console.log('Plans UI, privacy, Day layouts, navigation, RU/EN and themes passed');
 }finally{if(browser)await browser.close();server.kill();rmSync(dir,{recursive:true,force:true})}
})().catch(error=>{console.error(error);process.exit(1)});
