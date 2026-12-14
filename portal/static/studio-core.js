(function (global) {
  'use strict';
  const CATEGORIES = ['Account settings','Conversion tracking','Campaigns & bidding','Ads & assets','Keywords & quality','Targeting','Budgets'];
  const IMAGE_RULES = {
    MARKETING_IMAGE: {label:'Landscape image',ratio:1.91,width:600,height:314},
    SQUARE_MARKETING_IMAGE: {label:'Square image',ratio:1,width:300,height:300},
    LOGO: {label:'Square logo',ratio:1,width:128,height:128}
  };
  const lines = value => String(value || '').split('\n').map(x=>x.trim()).filter(Boolean);
  // Round 45: ad copy is per row now (an array of entries) for Search, still a
  // newline block for the legacy PMax path. Either shape becomes a clean list.
  const copyLines = value => Array.isArray(value)
    ? value.map(x => String(x == null ? '' : x).trim()).filter(Boolean)
    : lines(value);
  const moneyMicros = value => {
    const match = /^(\d{1,12})(?:\.(\d{1,6}))?$/.exec(String(value));
    if (!match) throw new Error('Enter a positive decimal amount with at most six decimal places.');
    const n = BigInt(match[1])*1000000n+BigInt((match[2]||'').padEnd(6,'0'));
    if (n<=0n || n>9223372036854775807n) throw new Error('Budget is outside the supported range.');
    return String(n);
  };
  function imageProblems(asset) {
    const errors=[], rule=IMAGE_RULES[asset.role];
    if(!rule) return ['Choose an image role.'];
    if(!['image/jpeg','image/png'].includes(asset.mime))errors.push('Use JPEG or PNG.');
    if(asset.bytes>5120*1024)errors.push('Image exceeds 5,120 KB.');
    if(!(asset.width>=rule.width && asset.height>=rule.height))errors.push(`Minimum ${rule.width} × ${rule.height}px.`);
    if(!asset.height || Math.abs(asset.width/asset.height-rule.ratio)>.025)errors.push(`Crop to ${rule.ratio}:1.`);
    return errors;
  }
  function validateDraft(d, client, media) {
    const errors=[];
    const add=(field,message)=>errors.push({field,message});
    if(!['SEARCH','PERFORMANCE_MAX'].includes(d.type))add('type','Choose Search or Performance Max.');
    if(!d.name.trim())add('name','Name the campaign.');
    if(d.name.length>128)add('name','Campaign name must be at most 128 characters.');
    if(!client.customerId || d.customerId!==client.customerId)add('customerId','Account scope changed. Reopen the draft.');
    if(d.currency!==client.currency || client.currency!==client.accountCurrency)add('currency','Client and account currencies must match for native budget writes.');
    // Round 47: conversion actions are account default (the account's primary
    // goals) or a chosen set of one or more actions, like Performance Max.
    const goalMode=d.goalMode||'ACCOUNT_DEFAULT';
    if(!['ACCOUNT_DEFAULT','SELECTED_ACTIONS'].includes(goalMode))add('goalMode','Choose account goals or specific conversion actions.');
    const chosenGoals=goalMode==='SELECTED_ACTIONS'
      ? (d.conversionActionIds||[]).map(id=>(client.goals||[]).find(g=>g.id===id)).filter(Boolean)
      : (client.goals||[]).filter(g=>g.primary);
    if(goalMode==='SELECTED_ACTIONS'){
      if(!(d.conversionActionIds||[]).length)add('goalMode','Select at least one conversion action, or use the account default goals.');
      else if(chosenGoals.length!==(d.conversionActionIds||[]).length)add('goalMode','A selected conversion action is no longer in the account. Refresh and select again.');
    } else if(!chosenGoals.length){
      add('goalMode','This account has no primary conversion goals. Select specific actions instead.');
    }
    try { const n=BigInt(moneyMicros(d.dailyBudget)); if(n<=0n)add('dailyBudget','Enter a positive budget amount.'); } catch(e){add('dailyBudget',e.message);}
    if(!['DAILY','TOTAL'].includes(d.budgetType||'DAILY'))add('budgetType','Choose a budget type.');
    // 2026-09-14 (Jefe): nine strategies, and each one that names a target
    // needs that target before the step can call itself complete. This list
    // and studio_host.BIDDING_STRATEGIES describe the same thing; the server
    // refuses anything it does not recognise, so a drift shows up as a refusal
    // rather than as a campaign bidding on something nobody chose.
    const BID_RULES={
      MAXIMIZE_CONVERSIONS:{},
      TARGET_CPA:{need:'targetCpa',label:'a target CPA'},
      MAXIMIZE_CONVERSION_VALUE:{value:true},
      TARGET_ROAS:{value:true,need:'targetRoasPercent',label:'a target ROAS'},
      MAXIMIZE_CLICKS:{},
      TARGET_IMPRESSION_SHARE:{need:'impressionSharePercent',label:'an impression share target'},
      MANUAL_CPC:{}};
    const bidRule=BID_RULES[d.bidding];
    if(!bidRule)add('bidding','Choose a supported bidding strategy.');
    else {
      if(bidRule.value && !chosenGoals.some(g=>g.hasValue))
        add('bidding','Value bidding needs at least one conversion action that records a value. An action whose revenue arrives with each conversion counts; one with neither recorded value nor a default value does not.');
      if(bidRule.need && !String(d[bidRule.need]||'').trim())
        add('bidding','This strategy needs '+bidRule.label+'.');
      if(bidRule.need && String(d[bidRule.need]||'').trim() && !(parseFloat(d[bidRule.need])>0))
        add('bidding','Enter '+bidRule.label+' as a number greater than zero.');
      if(d.bidding==='TARGET_IMPRESSION_SHARE' && parseFloat(d.impressionSharePercent)>100)
        add('bidding','Impression share cannot be more than 100 percent.');
    }
    const realDate=value=>/^\d{4}-\d{2}-\d{2}$/.test(value)&&!Number.isNaN(Date.parse(value))&&new Date(value).toISOString().slice(0,10)===value;
    if(!realDate(d.startDate))add('startDate','Set a valid campaign start date.');
    // 2026-09-14 (Jefe): a draft restored from storage carries the dates it was
    // saved with, which go stale on their own. The step used to call itself
    // Complete and Google refused the campaign afterwards, so the tracker said
    // Nothing outstanding while nothing could publish. The account's own today
    // is the one that counts, not the browser's.
    else if(client.accountToday && d.startDate < client.accountToday)
      add('startDate','The start date has passed. Set it to '+client.accountToday+' or later.');
    if(d.endDate&&!realDate(d.endDate))add('endDate','Set a valid end date.');
    if(d.endDate && d.endDate<d.startDate)add('endDate','End date must follow the start date.');
    // Round 47: a total campaign budget spends over a fixed window, so Google
    // requires a start and an end date. A daily budget needs neither.
    if((d.budgetType==='TOTAL')&&(!realDate(d.startDate)||!realDate(d.endDate)))add('budgetType','A total campaign budget needs both a start date and an end date.');
    if(!d.allCountries && !(Array.isArray(d.locations)&&d.locations.length) && !(Array.isArray(d.proximities)&&d.proximities.length))add('locations','Choose a location or radius, or All countries and territories.');
    if(!['PRESENCE','PRESENCE_OR_INTEREST'].includes(d.geoTargetType))add('geoTargetType','Choose a location option.');
    if(!client.languages.some(l=>l.id===d.languageId))add('languageId','Choose a catalog language.');
    try {const u=new URL(d.finalUrl);if(u.protocol!=='https:' || u.username || u.password)throw new Error();}catch(e){add('finalUrl','Enter an HTTPS landing page URL without credentials.');}
    if(d.type==='SEARCH') {
      // Round 45: one or more ad groups, each with its own responsive search
      // ad copy and keywords, mirroring the way PMax carries asset groups.
      const groups=Array.isArray(d.groups)?d.groups:[];
      if(!groups.length)add('groups','Add at least one ad group.');
      if(groups.length>100)add('groups','At most 100 ad groups.');
      const seen=new Set();
      groups.forEach((g,i)=>{
        const where='Ad group '+(i+1);
        const nm=String(g.name||'').trim();
        if(!nm)add('groups',where+': name the ad group.');
        else{const key=nm.toLowerCase();if(seen.has(key))add('groups',where+': that ad group name is used twice.');seen.add(key);}
        for(const [field,min,max,chars,label] of [['headlines',3,15,30,'headlines'],['descriptions',2,4,90,'descriptions']]){
          const values=copyLines(g[field]);
          if(values.length<min||values.length>max)add('groups',where+`: provide ${min}–${max} ${label}.`);
          if(values.some(v=>[...v].length>chars))add('groups',where+`: each ${label.slice(0,-1)} must be at most ${chars} characters.`);
          if(new Set(values.map(v=>v.toLowerCase())).size!==values.length)add('groups',where+`: remove duplicate ${label}.`);
        }
        const kw=lines(g.keywords);
        if(!kw.length)add('groups',where+': add at least one keyword.');
        if(kw.length>1000||kw.some(k=>[...k].length>80))add('groups',where+': at most 1,000 keywords, each up to 80 characters.');
        if(!['EXACT','PHRASE','BROAD'].includes(g.matchType))add('groups',where+': choose a keyword match type.');
      });
      const negs=lines(d.negativeKeywords);
      if(negs.length>500)add('negativeKeywords','At most 500 negative keywords here. A larger list belongs in a shared negative list in Google Ads.');
      if(negs.some(k=>[...k].length>80))add('negativeKeywords','A negative keyword is over 80 characters.');
      if(negs.length && !['EXACT','PHRASE','BROAD'].includes(d.negativeMatch))add('negativeMatch','Choose a match type for the negative keywords.');
    } else {
      if(!String(d.groupName||'').trim())add('groupName','Name the asset group.');
      for(const [field,min,max,chars] of [['headlines',3,15,30],['descriptions',2,5,90]]){
        const values=copyLines(d[field]);
        if(values.length<min || values.length>max)add(field,`Provide ${min}–${max} ${field}, one per line.`);
        if(values.some(v=>[...v].length>chars))add(field,`Each ${field==='headlines'?'headline':'description'} must be at most ${chars} characters (Google validation is authoritative).`);
        if(new Set(values.map(v=>v.toLowerCase())).size!==values.length)add(field,'Remove duplicate copy.');
      }
      const longs=copyLines(d.longHeadlines);
      if(longs.length<1 || longs.length>5 || longs.some(t=>[...t].length>90))add('longHeadlines','Provide 1–5 long headlines, each at most 90 characters.');
      if(!d.businessName.trim() || [...d.businessName].length>25)add('businessName','Business name must contain 1–25 characters.');
      if(lines(d.searchThemes).length>50||lines(d.searchThemes).some(t=>[...t].length>80))add('searchThemes','Use at most 50 search themes, each up to 80 characters.');
      for(const role of Object.keys(IMAGE_RULES)){
        const assets=media.filter(m=>d.assetIds.includes(m.id)&&m.role===role);
        if(!assets.length)add('assetIds','Add a '+IMAGE_RULES[role].label.toLowerCase()+'.');
        const max=role==='LOGO'?5:20;
        if(assets.length>max)add('assetIds',`At most ${max} ${IMAGE_RULES[role].label.toLowerCase()} assets.`);
        assets.forEach(a=>imageProblems(a).forEach(message=>add('assetIds',a.name+': '+message)));
      }
    }
    return errors;
  }
  function plan(d,client,media){
    const errors=validateDraft(d,client,media);if(errors.length)throw new Error(errors.map(e=>e.message).join('\n'));
    const campaign={name:d.name,type:d.type,status:'PAUSED',goalMode:(d.goalMode==='SELECTED_ACTIONS'?'SELECTED_ACTIONS':'ACCOUNT_DEFAULT'),conversionActionIds:(d.goalMode==='SELECTED_ACTIONS'?(d.conversionActionIds||[]).slice():[]),budgetType:(d.budgetType==='TOTAL'?'TOTAL':'DAILY'),budgetMicros:moneyMicros(d.dailyBudget),bidding:d.bidding,
      // 2026-09-14: the targets travel with the strategy that needs them.
      // Without this the draft held the number, the wire format dropped it,
      // and the server refused the campaign for a missing target the person
      // had already typed. Empty strings are sent as absent so the server's
      // own "this strategy needs its target" check still fires.
      ...(String(d.targetCpa||'').trim()?{targetCpa:String(d.targetCpa).trim()}:{}),
      ...(String(d.targetRoasPercent||'').trim()?{targetRoasPercent:String(d.targetRoasPercent).trim()}:{}),
      ...(String(d.cpcCeiling||'').trim()?{cpcCeiling:String(d.cpcCeiling).trim()}:{}),
      ...(String(d.impressionSharePercent||'').trim()?{impressionSharePercent:String(d.impressionSharePercent).trim()}:{}),
      ...(d.impressionLocation?{impressionLocation:d.impressionLocation}:{}),
      startDate:d.startDate,endDate:d.endDate||null,locations:(d.locations||[]).slice(),excludedLocations:(d.excludedLocations||[]).slice(),geoTargetType:d.geoTargetType||'PRESENCE_OR_INTEREST',proximities:(d.proximities||[]).map(p=>p.place?({radius:p.radius,unit:p.unit,place:p.place,countryCode:p.countryCode||'US'}):({radius:p.radius,unit:p.unit,lat:p.lat,lon:p.lon})),allCountries:!!d.allCountries,languageId:d.languageId,finalUrl:d.finalUrl,urlExpansion:d.type==='PERFORMANCE_MAX'&&!!d.urlExpansion};
    const head={schemaVersion:1,kind:'campaign_draft',id:d.id,revision:d.revision,clientSlug:client.slug,customerId:client.customerId,currency:client.currency,contextRevision:client.contextRevision};
    if(d.type==='SEARCH'){
      const negMatch=d.negativeMatch||'PHRASE';
      campaign.negativeMatch=negMatch;
      campaign.negativeKeywords=lines(d.negativeKeywords).map(text=>({text,matchType:negMatch}));
      return {...head,campaign,groups:(d.groups||[]).map(g=>({name:String(g.name||'').trim(),headlines:copyLines(g.headlines),descriptions:copyLines(g.descriptions),keywords:lines(g.keywords).map(text=>({text,matchType:g.matchType||'PHRASE'}))}))};
    }
    return {...head,campaign,
      group:{name:d.groupName,headlines:copyLines(d.headlines),descriptions:copyLines(d.descriptions),businessName:d.businessName,longHeadlines:copyLines(d.longHeadlines),searchThemes:lines(d.searchThemes),assets:media.filter(a=>d.assetIds.includes(a.id)).map(({id,role,name,mime,bytes,width,height,resourceName})=>({id,role,name,mime,bytes,width,height,resourceName:resourceName||null}))}};
  }
  const AUDIT_RULES=[
    ['A01',0,'Auto-tagging enabled','autoTagging',true,'Enable auto-tagging','Tracking'],
    ['A02',0,'Account currency matches client','currencyMatches',true,'Review account currency','Review'],
    ['C01',1,'Selected goal is primary','goalPrimary',true,'Review conversion goal settings','Conversion goals'],
    ['C02',1,'Selected action has recent observations','goalHasData',true,'Investigate conversion tracking','Review'],
    ['B01',2,'Bidding strategy fits selected goal','biddingFitsGoal',true,'Review bidding strategy','Bidding'],
    ['B02',2,'No campaigns limited by budget','budgetLimited',false,'Review budget constraints','Budget'],
    ['R01',3,'No disapproved ads','disapprovedAds',0,'Review policy evidence','Review'],
    ['R02',3,'Required assets present','requiredAssetsPresent',true,'Complete required creative','Creative'],
    ['K01',4,'Negative keyword conflicts absent','negativeConflicts',0,'Review conflicting negatives','Keywords'],
    ['K02',4,'Quality Score diagnostic available','qualityScoreAvailable',true,'Review available keyword evidence','Review'],
    ['T01',5,'Location mode matches client intent','locationModeMatches',true,'Review geographic targeting','Targeting'],
    ['T02',5,'Search network settings match plan','networkMatches',true,'Review network settings','Targeting'],
    ['P01',6,'Dated client plan saved','datedPlanPresent',true,'Set a dated client plan','Budget'],
    ['P02',6,'Pacing within configured tolerance','pacingWithinTolerance',true,'Review campaign allocation','Budget']
  ];
  function audit(snapshot){
    return AUDIT_RULES.map(([id,cat,title,field,expected,action,kind])=>{
      const v=snapshot.values[field],applicable=!(snapshot.notApplicable||[]).includes(field);
      return {id,category:CATEGORIES[cat],title,field,expected,observed:v??null,status:!applicable?'not_applicable':v===undefined||v===null?'data_needed':v===expected?'pass':'review',action,kind,source:snapshot.source,observedAt:snapshot.observedAt,scope:snapshot.scope};
    });
  }
  const api={CATEGORIES,IMAGE_RULES,moneyMicros,imageProblems,validateDraft,plan,audit};
  global.SeptemberStudioCore=api;if(typeof module!=='undefined')module.exports=api;
})(typeof window!=='undefined'?window:globalThis);
