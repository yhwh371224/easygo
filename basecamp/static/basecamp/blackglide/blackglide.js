// Hero image ken-burns effect
window.addEventListener('load',function(){
  var img=document.getElementById('heroImg');
  if(img) setTimeout(function(){img.classList.add('loaded');},100);
});

// Tab switching
function switchTab(tab){
  document.querySelectorAll('.btab').forEach((b,i)=>{
    const tabs=['airport','hourly','wedding','corporate'];
    b.classList.toggle('active',tabs[i]===tab);
  });
  document.querySelectorAll('.bform').forEach(f=>f.classList.remove('active'));
  document.getElementById('tab-'+tab).classList.add('active');
}

// Calculate Price hands the trip over to the inquiry page (/inquiry/), which
// prefills it and asks for contact details and child seats — easygo's flow.
function goInquiry(params){
  const qs=new URLSearchParams();
  Object.keys(params).forEach(k=>{ if(params[k]) qs.set(k,params[k]); });
  window.location.href='https://blackglide.com.au/inquiry/'+(qs.toString()?'?'+qs:'');
}

function calcPrice(type){
  if(type==='airport'){
    const dt=val('ap-date');
    goInquiry({pickup:val('ap-from'),dropoff:val('ap-to'),date:dt.slice(0,10),
      time:dt.slice(11,16),passengers:val('ap-pax'),service:'airport'});
  } else if(type==='hourly'){
    goInquiry({pickup:val('hr-from'),passengers:val('hr-pax'),
      service:'hourly',hours:val('hr-hours')});
  } else if(type==='wedding'){
    goInquiry({pickup:val('wd-loc'),date:val('wd-date'),passengers:val('wd-pax'),
      service:'wedding',hours:val('wd-hours')});
  } else if(type==='corporate'){
    const vol=document.getElementById('co-volume').value;
    const discounts={'1-5':'Standard rates apply','5-20':'5% volume discount','20-50':'10% volume discount','50+':'15%+ custom pricing'};
    document.getElementById('pc-msg').textContent=discounts[vol];
    document.getElementById('price-corporate').style.display='block';
  }
}

// All booking actions fill in the booking form further down this page
// (#bookingForm, which posts to the home view) and scroll to it.

function val(id){
  const el=document.getElementById(id);
  return el?el.value.trim():'';
}

function setVal(id,value){
  const el=document.getElementById(id);
  if(!el||!value) return;
  // flatpickr date fields show an altInput, so go through the picker.
  if(el._flatpickr) el._flatpickr.setDate(value,true);
  else el.value=value;
}

function fillBookingForm(type,pickup,dropoff,dateTime,passengers){
  // The type is the service key itself (blog.models.vehicle.SERVICE_TYPES).
  setVal('bg-service',type);
  setVal('bg-pickup',pickup);
  setVal('bg-dropoff',dropoff);
  if(dateTime){
    setVal('bg-date',dateTime.slice(0,10));
    if(dateTime.length>10) setVal('bg-pickup-time',dateTime.slice(11,16));
  }
  setVal('bg-pax',passengers);
  document.getElementById('contact').scrollIntoView({behavior:'smooth'});
  const first=document.getElementById('bg-first');
  if(first) setTimeout(()=>first.focus({preventScroll:true}),600);
}

function bookOnline(type){
  if(type==='airport') fillBookingForm(type,val('ap-from'),val('ap-to'),val('ap-date'),val('ap-pax'));
  else if(type==='hourly') fillBookingForm(type,val('hr-from'),'','',val('hr-pax'));
  else if(type==='wedding') fillBookingForm(type,val('wd-loc'),'',val('wd-date'),val('wd-pax'));
  else fillBookingForm(type);
}

// Return booking: show the return fields, require a return date, and default
// the return route to the outbound route reversed.
(function(){
  const toggle=document.getElementById('bg-return');
  const box=document.getElementById('bg-return-fields');
  if(!toggle||!box) return;
  function sync(){
    box.hidden=!toggle.checked;
    document.getElementById('bg-return-date').required=toggle.checked;
    if(toggle.checked){
      const retPickup=document.getElementById('bg-return-pickup');
      const retDropoff=document.getElementById('bg-return-dropoff');
      if(!retPickup.value) retPickup.value=val('bg-dropoff');
      if(!retDropoff.value) retDropoff.value=val('bg-pickup');
    }
  }
  toggle.addEventListener('change',sync);
  sync();
  // Return date can't be before the pickup date.
  const date=document.getElementById('bg-date');
  const retDate=document.getElementById('bg-return-date');
  // Both are flatpickr calendars (date-picker.js, deferred), so set its
  // minDate once it's initialised; the plain min covers it before then.
  function syncMin(){
    retDate.min=date.value||'';
    if(retDate._flatpickr) retDate._flatpickr.set('minDate',date.value||null);
  }
  date.addEventListener('change',syncMin);
  syncMin();
  window.addEventListener('load',syncMin);
})();

// No pickups at midnight — auto-correct 00:xx to 12:xx PM (noon)
document.querySelectorAll('input[type="time"][data-no-midnight]').forEach(function(timeInput){
  const note=timeInput.parentElement.querySelector('.f-midnight-note');
  timeInput.addEventListener('change',function(){
    const hh=parseInt(this.value.split(':')[0],10);
    if(hh===0){
      this.value='12'+this.value.slice(2);
      if(!note) return;
      note.classList.add('is-shown');
      clearTimeout(timeInput._noteTimer);
      timeInput._noteTimer=setTimeout(()=>{note.classList.remove('is-shown');},4000);
    }
  });
});

// Mobile menu
(function(){
  const btn=document.getElementById('navToggle');
  const links=document.getElementById('navLinks');
  if(!btn||!links) return;
  btn.addEventListener('click',function(){
    const open=links.classList.toggle('is-open');
    btn.setAttribute('aria-expanded',String(open));
  });
  links.querySelectorAll('a').forEach(a=>a.addEventListener('click',()=>{
    links.classList.remove('is-open');
    btn.setAttribute('aria-expanded','false');
  }));
})();

// Day / night mode toggle. Stored as localStorage "theme" = "dark"/"light",
// the same key templates/base.html pages use.
(function(){
  const btn=document.getElementById('themeToggle');
  if(!btn) return;
  const root=document.documentElement;
  const sync=()=>btn.setAttribute('aria-pressed',String(root.getAttribute('data-theme')==='dark'));
  sync();
  btn.addEventListener('click',()=>{
    const dark=root.getAttribute('data-theme')!=='dark';
    root.setAttribute('data-theme',dark?'dark':'light');
    try{ localStorage.setItem('theme',dark?'dark':'light'); }catch(e){}
    sync();
  });
})();

// Home page coverage tabs (Sydney · Melbourne · Brisbane · Gold Coast).
function showCity(city,focusTab){
  const tabs=document.querySelectorAll('[data-city-tab]');
  if(!document.getElementById('city-'+city)) return;
  tabs.forEach(t=>{
    const on=t.dataset.cityTab===city;
    t.classList.toggle('active',on);
    t.setAttribute('aria-selected',on?'true':'false');
    t.tabIndex=on?0:-1;
    if(on&&focusTab) t.focus();
  });
  document.querySelectorAll('.coverage-inner[data-city]').forEach(p=>{
    p.hidden=p.dataset.city!==city;
  });
}

document.querySelectorAll('[data-city-tab]').forEach((tab,i,all)=>{
  tab.addEventListener('click',()=>showCity(tab.dataset.cityTab));
  tab.addEventListener('keydown',e=>{
    const step=e.key==='ArrowRight'?1:e.key==='ArrowLeft'?-1:0;
    if(!step) return;
    e.preventDefault();
    showCity(all[(i+step+all.length)%all.length].dataset.cityTab,true);
  });
});

// Deep link to a city tab, e.g. /#city-melbourne
if(location.hash.startsWith('#city-')){
  showCity(location.hash.slice(6));
  const cov=document.getElementById('coverage');
  if(cov) cov.scrollIntoView();
}
