(function(){
  'use strict';
  var button=document.getElementById('landing-cart-button');
  if(!button)return;
  var configUrl=button.dataset.configUrl;
  fetch(configUrl,{credentials:'same-origin',headers:{'Accept':'application/json'}})
    .then(function(response){if(!response.ok)throw new Error('Cart config unavailable');return response.json()})
    .then(function(payload){
      var c=payload&&payload.data;
      if(!payload.success||!c||c.enabled!==true||!/^https:\/\//i.test(c.destination_url||''))return;
      button.href=c.destination_url;
      button.hidden=false;
      var effects=c.effects||{},active=c.effects_enabled===true;
      button.dataset.effects=active?'on':'off';
      button.dataset.float=active&&effects.floating_movement?'on':'off';
      button.dataset.colour=active&&effects.auto_colour?'on':'off';
      button.dataset.ring=active&&effects.luminous_ring?'on':'off';
      button.dataset.hover=active&&effects.hover_effects?'on':'off';
      button.dataset.idle=active&&effects.idle_animation?'on':'off';
    })
    .catch(function(){button.hidden=true});
})();
