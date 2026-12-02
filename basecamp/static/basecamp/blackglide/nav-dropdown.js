// Nav dropdowns (About, Cities): click toggles one and closes the others
// (desktop also opens on hover via CSS); an outside click or Escape closes them.
(function(){
  const dds=document.querySelectorAll('.nav-dd');
  if(!dds.length) return;
  function setOpen(dd,open){
    dd.classList.toggle('is-open',open);
    dd.querySelector('.nav-dd-btn').setAttribute('aria-expanded',String(open));
  }
  dds.forEach(dd=>{
    dd.querySelector('.nav-dd-btn').addEventListener('click',()=>{
      const open=!dd.classList.contains('is-open');
      dds.forEach(other=>setOpen(other,false));
      setOpen(dd,open);
    });
  });
  document.addEventListener('click',e=>{
    dds.forEach(dd=>{ if(!dd.contains(e.target)) setOpen(dd,false); });
  });
  document.addEventListener('keydown',e=>{
    if(e.key!=='Escape') return;
    dds.forEach(dd=>{
      if(dd.classList.contains('is-open')){ setOpen(dd,false); dd.querySelector('.nav-dd-btn').focus(); }
    });
  });
})();
