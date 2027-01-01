(function(){
  'use strict';
  var button=document.getElementById('landing-cart-button');
  if(!button)return;
  var cartInstance=null,appliedSignature='';

  function start(config){
    if(!config||config.enabled!==true||!/^https:\/\//i.test(config.destination_url||''))return;
    var effects=config.effects||{};
    var active=config.effects_enabled===true;
    var cart=window.FloatingCart(button,{
      url:config.destination_url,
      side:'right',
      theme:'violet',
      animate:active,
      floatingMovement:active&&effects.floating_movement===true,
      autoColor:active&&effects.auto_colour===true,
      luminousRing:active&&effects.luminous_ring===true,
      hoverEffects:active&&effects.hover_effects===true,
      idleAnimation:active&&effects.idle_animation===true,
      tooltip:'Explore your cart'
    });
    button.hidden=false;
    return cart;
  }

  window.FloatingCart=function(el,options){
    var o=Object.assign({side:'right',theme:'violet',animate:true,floatingMovement:true,autoColor:true,luminousRing:true,hoverEffects:true,idleAnimation:true,tooltip:'Explore your cart',interval:[3000,6000]},options||{});
    var q=function(selector){return el.querySelector(selector)};
    var move=q('.fpc__move'),trail=q('.fpc__trail'),tip=q('.fpc__tip');
    var motion=window.matchMedia('(prefers-reduced-motion: reduce)');
    var controller=new AbortController(),themes=['cyan','blue','violet'];
    var timer,animations=[],previous='',hover=false,keyboardFocus=false,touch=false;
    var themeIndex=Math.max(themes.indexOf(o.theme),0);

    el.href=o.url;
    el.dataset.side=o.side;
    el.dataset.theme=o.theme;
    el.dataset.hover=o.hoverEffects?'on':'off';
    el.dataset.floating=o.floatingMovement?'on':'off';
    el.dataset.colour=o.autoColor?'on':'off';
    el.dataset.ring=o.luminousRing?'on':'off';
    el.dataset.idle=o.idleAnimation?'on':'off';
    el.classList.toggle('fpc--alive',o.animate&&o.luminousRing&&!motion.matches);
    tip.textContent=o.tooltip;

    function busy(){return hover||keyboardFocus||touch||document.hidden}
    function stop(){
      animations.forEach(function(animation){animation.cancel()});
      animations=[];
      el.classList.remove('fpc--charge');
    }
    function setTheme(theme){
      if(themes.indexOf(theme)<0)return;
      themeIndex=themes.indexOf(theme);
      el.dataset.theme=theme;
    }
    function play(mode){
      if(!o.animate||motion.matches||busy()||animations.length||typeof move.animate!=='function')return false;
      if((mode==='shift'||mode==='dash')&&!o.floatingMovement)return false;
      if(mode==='charge'&&!o.idleAnimation)return false;
      var direction=o.side==='left'?1:-1;
      var distance=Math.max(0,Math.min(window.innerWidth-el.offsetWidth-48,520))*direction;
      function translate(px,extra){return 'translateX('+px+'px) '+(extra||'')}
      var frames,duration;
      if(mode==='dash'){
        frames=[{transform:translate(0)},{transform:translate(-6*direction,'scale(.9,1.08)'),offset:.14},{transform:translate(distance,'skewX('+-16*direction+'deg) scale(1.15,.9)'),offset:.34},{transform:translate(distance),offset:.44},{transform:translate(distance),offset:.6},{transform:translate(0,'skewX('+16*direction+'deg) scale(1.15,.9)'),offset:.82},{transform:translate(0,'scale(.92,1.06)'),offset:.9},{transform:translate(0)}];
        duration=1700;
      }else if(mode==='charge'){
        frames=[];
        for(var i=0;i<=24;i++)frames.push({transform:i%24?translate(i%2?1.5:-1.5,'translateY(-5px) scale(1.07)'):'none'});
        duration=2200;
      }else{
        frames=[{transform:'none'},{transform:'translate('+12*direction+'px,-10px) rotate('+7*direction+'deg) scale(1.07)'},{transform:'none'}];
        duration=1300;
      }
      var main=move.animate(frames,{duration:duration,easing:mode==='charge'?'linear':'ease-in-out'});
      animations=[main];
      if(mode==='dash'){
        function trailFrame(opacity,scale,offset){return{opacity:opacity,transform:'scaleX('+scale+')',offset:offset}}
        animations.push(trail.animate([trailFrame(0,1,0),trailFrame(0,1,.14),trailFrame(1,1,.24),trailFrame(0,1,.43),trailFrame(0,-1,.6),trailFrame(1,-1,.7),trailFrame(0,-1,.88),trailFrame(0,1,1)],{duration:duration}));
      }
      if(mode==='charge')el.classList.add('fpc--charge');
      main.onfinish=stop;
      return true;
    }
    function schedule(){
      clearTimeout(timer);
      if(motion.matches||!o.animate||keyboardFocus){stop();return}
      if(!o.floatingMovement&&!o.idleAnimation&&!o.autoColor)return;
      if(busy()){animations.forEach(function(animation){animation.pause()});return}
      animations.forEach(function(animation){animation.play()});
      timer=setTimeout(function(){
        var modes=['still'];
        if(o.floatingMovement)modes.push('shift','dash');
        if(o.idleAnimation)modes.push('charge');
        modes=modes.filter(function(mode){return mode!==previous});
        previous=modes[Math.floor(Math.random()*modes.length)]||'still';
        if(previous!=='still')play(previous);
        if(o.autoColor&&!motion.matches){themeIndex=(themeIndex+1)%themes.length;setTheme(themes[themeIndex])}
        schedule();
      },o.interval[0]+Math.random()*(o.interval[1]-o.interval[0]));
    }
    function listen(target,name,handler){target.addEventListener(name,handler,{signal:controller.signal,passive:name!=='click'})}
    listen(el,'pointerenter',function(event){if(event.pointerType!=='touch'){hover=true;schedule()}});
    listen(el,'pointerleave',function(){hover=false;schedule()});
    listen(el,'pointerdown',function(){touch=true;schedule()});
    ['pointerup','pointercancel'].forEach(function(name){listen(window,name,function(){if(touch){touch=false;schedule()}})});
    listen(el,'focus',function(){keyboardFocus=el.matches(':focus-visible');schedule()});
    listen(el,'blur',function(){keyboardFocus=false;schedule()});
    listen(window,'pageshow',function(){touch=hover=false;schedule()});
    listen(document,'visibilitychange',schedule);
    listen(motion,'change',function(){el.classList.toggle('fpc--alive',o.animate&&o.luminousRing&&!motion.matches);schedule()});
    schedule();
    return{setTheme:setTheme,play:play,destroy:function(){clearTimeout(timer);stop();controller.abort()}};
  };

  function applyPayload(payload){
    if(!payload||payload.success!==true||!payload.data)return;
    var config=payload.data,signature=JSON.stringify(config);
    if(signature===appliedSignature)return;
    appliedSignature=signature;
    if(cartInstance){cartInstance.destroy();cartInstance=null}
    if(config.enabled!==true||!/^https:\/\//i.test(config.destination_url||'')){
      button.hidden=true;
      button.removeAttribute('href');
      return;
    }
    cartInstance=start(config);
  }
  function requestConfig(){
    fetch(button.dataset.configUrl,{credentials:'same-origin',headers:{Accept:'application/json'}})
      .then(function(response){if(!response.ok)throw new Error('Cart configuration unavailable');return response.json()})
      .then(applyPayload)
      .catch(function(){/* retain the last valid state if live refresh fails */});
  }

  requestConfig();
  if(window.TenantLive){
    window.TenantLive.register({
      resource:'landing-cart-button',
      url:button.dataset.configUrl,
      minMs:5000,
      onData:applyPayload,
      onError:function(){/* the last valid button state stays usable during a transient outage */}
    });
  }else{
    window.setInterval(requestConfig,5000);
  }
})();
