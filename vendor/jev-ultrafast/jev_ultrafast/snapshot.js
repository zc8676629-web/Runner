(() => {
  if (!document.body) return null;
  const cache = window.__jevFast ||= {ids:new WeakMap(), nodes:new Map(), next:1};
  const identity = e => {
    if (!cache.ids.has(e)) cache.ids.set(e,cache.next++);
    const id=cache.ids.get(e); cache.nodes.set(id,e); return id;
  };
  for (const [id,e] of cache.nodes) if (!e.isConnected) cache.nodes.delete(id);
  const safe = e => !['password','file','hidden'].includes(e.type);
  const visible = e => !e.closest('[aria-hidden="true"],[inert]') &&
    e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true});
  const generatedText=(e,pseudo)=>{
    const style=getComputedStyle(e,pseudo), content=style.content;
    if (!content || content.length>512 || style.display==='none' ||
      style.visibility==='hidden' || Number(style.opacity)===0) return '';
    // Accept only complete CSS string literals, never functions or executable syntax.
    const whitespace=ch=>/[\t\n\f\r ]/.test(ch||'');
    const parts=[]; let i=0;
    while (i<content.length) {
      while (i<content.length && whitespace(content[i])) i++;
      if (i===content.length) break;
      const quote=content[i++];
      if (quote!=='"' && quote!=="'") return '';
      let part='', closed=false;
      while (i<content.length) {
        const ch=content[i++];
        if (ch===quote) {closed=true; break;}
        if (/^[\n\r\f]$/.test(ch)) return '';
        if (ch!=='\\') {part+=ch; continue;}
        if (i===content.length) return '';
        const escaped=content[i];
        if (/^[\n\r\f]$/.test(escaped)) {
          i++; if (escaped==='\r' && content[i]==='\n') i++;
          continue;
        }
        const hex=content.slice(i).match(/^[\da-f]{1,6}/i);
        if (hex) {
          i+=hex[0].length;
          if (whitespace(content[i])) {
            const space=content[i++]; if (space==='\r' && content[i]==='\n') i++;
          }
          const code=parseInt(hex[0],16);
          part+=String.fromCodePoint(!code || code>0x10ffff ||
            code>=0xd800 && code<=0xdfff ? 0xfffd : code);
        } else part+=content[i++];
      }
      if (!closed) return '';
      parts.push(part);
    }
    const text=parts.join(' ').replace(/\s+/g,' ').trim();
    // Symbols, icon-font glyphs and empty strings cannot identify an action alone.
    return /[\p{L}\p{N}]/u.test(text) ? text.slice(0,160) : '';
  };
  const renderedText=e=>e.tagName==='INPUT' ? '' :
    [generatedText(e,'::before'),e.innerText?.trim(),generatedText(e,'::after')]
      .filter(Boolean).join(' ').trim();
  const fieldSelector='input,textarea,select,[contenteditable="true"],'+
    '[role="textbox"],[role="searchbox"],[role="combobox"],[role="spinbutton"]';
  const labelsByFor=new Map();
  for (const label of document.querySelectorAll('label[for]')) {
    const id=label.htmlFor;
    if (!id) continue;
    if (!labelsByFor.has(id)) labelsByFor.set(id,[]);
    labelsByFor.get(id).push(label);
  }
  const nearbyLabel=(e,seen)=>{
    if (!e.matches(fieldSelector) || ['button','submit','reset','image'].includes(e.type)) return '';
    for (let scope=e.parentElement; scope &&
      !scope.matches('form,body,html,dialog,[role="dialog"],main,article,section');
      scope=scope.parentElement) {
      // A composite widget and its internal input count as one field group.
      // Ancestor names must not be inherited by unrelated sibling fields.
      const fields=[...scope.querySelectorAll(fieldSelector)].filter(c=>safe(c) && visible(c));
      const groups=fields.filter(c=>!fields.some(other=>other!==c && other.contains(c)));
      if (groups.length>1) return '';
      if (groups.length!==1 || !(groups[0]===e || groups[0].contains(e))) continue;
      const nested=new Set(seen); nested.add(scope);
      const referenced=(scope.getAttribute('aria-labelledby')||'').split(/\s+/)
        .map(id=>name(document.getElementById(id),new Set(nested))).filter(Boolean).join(' ');
      if (referenced || scope.getAttribute('aria-label'))
        return referenced || scope.getAttribute('aria-label');
      // Composite widgets may put the label's target ID on a wrapping element.
      const associated=[...new Set((labelsByFor.get(scope.id)||[])
        .map(label=>name(label,new Set(nested))).filter(Boolean))];
      if (associated.length) return associated.length===1 ? associated[0] : '';
      // An unassociated label is useful only inside a single-field container.
      const labels=[...scope.querySelectorAll('label')].filter(visible);
      if (labels.length===1) return name(labels[0],nested);
    }
    return '';
  };
  const name = (e,seen=new Set()) => {
    if (!e || seen.has(e)) return '';
    seen.add(e);
    const referenced=(e.getAttribute('aria-labelledby')||'').split(/\s+/)
      .map(id=>name(document.getElementById(id),seen)).filter(Boolean).join(' ');
    return referenced || e.getAttribute('aria-label') ||
      [...(e.labels||[])].map(l=>name(l,seen)).filter(Boolean).join(' ') ||
      nearbyLabel(e,seen) ||
      (['button','submit','reset'].includes(e.type) ? e.value : '') || renderedText(e) ||
      e.getAttribute('alt') ||
      (e.tagName==='INPUT' ? '' : [...e.childNodes].map(n=>n.nodeType===3 ? n.textContent :
        n.nodeType===1 && n.getAttribute('aria-hidden')!=='true' ? name(n,seen) : '').join(' ').trim()) ||
      e.getAttribute('title') || e.getAttribute('placeholder') || '';
  };
  const roles=['button','link','checkbox','radio','switch','tab','menuitem','menuitemradio',
    'option','gridcell','combobox','textbox','searchbox','spinbutton'];
  const selector='a[href],button,input,textarea,select,summary,[contenteditable="true"],'+
    roles.map(role=>'[role="'+role+'"]').join(',');
  // Some frameworks bind clicks to ordinary elements without a semantic role.
  // Require an actual click handler; inherited pointer styling alone is not evidence.
  const hasClickHandler = e => {
    if (typeof e.onclick==='function') return true;
    const propsKey=Object.keys(e).find(k=>k.startsWith('__reactProps$'));
    return !!propsKey && typeof e[propsKey]?.onClick==='function';
  };
  const customClickable = e => hasClickHandler(e) && getComputedStyle(e).cursor==='pointer';
  const role = e => {
    const explicit=e.getAttribute('role');
    if (roles.includes(explicit)) return explicit;
    if (e.tagName==='BUTTON' || e.tagName==='SUMMARY') return 'button';
    if (e.tagName==='A') return 'link';
    if (e.tagName==='SELECT') return 'combobox';
    if (e.tagName==='TEXTAREA' || e.isContentEditable) return 'textbox';
    if (e.tagName==='INPUT') {
      if (['checkbox','radio'].includes(e.type)) return e.type;
      if (['button','submit','reset','image'].includes(e.type)) return 'button';
      if (e.type==='search') return 'searchbox';
      if (e.type==='number') return 'spinbutton';
      if (['text','email','url','tel'].includes(e.type)) return 'textbox';
    }
    return customClickable(e) ? 'button' : null;
  };
  cache.name=name; cache.role=role;
  // Host-side reveal may register one explicitly resolved public control even
  // before its center enters the viewport. Never register editable/private fields.
  cache.registerControl=e=>{
    if (!e?.isConnected || !visible(e) || e.isContentEditable ||
        ['TEXTAREA','SELECT'].includes(e.tagName)) return null;
    if (e.tagName==='INPUT' && !['button','submit','reset','image','checkbox','radio'].includes(e.type)) return null;
    const r=e.getBoundingClientRect();
    if (r.width<=0 || r.height<=0 || !['button','link','checkbox','radio','switch','tab',
        'menuitem','menuitemradio','option'].includes(role(e))) return null;
    return identity(e);
  };
  cache.pageKey=()=>[performance.timeOrigin,location.href,scrollX,scrollY,innerWidth,innerHeight,
    [...document.querySelectorAll('input,textarea,select')].filter(safe)
      .map(e=>[identity(e),e.value,e.checked,e.selectedIndex,e.disabled,e.readOnly])];
  cache.guard=e=>{
    if (!e?.isConnected || !visible(e)) return null;
    const scope=e.closest('form,dialog,[role="dialog"],article,li,tr,[role="row"]') || e.parentElement;
    return [identity(e),role(e),name(e),e.value??null,e.checked??null,e.selectedIndex??null,
      e.readOnly??null,e.matches(':disabled'),e.getAttribute('aria-disabled'),
      e.getAttribute('aria-expanded'),e.getAttribute('aria-checked'),e.getAttribute('aria-selected'),
      e.getAttribute('href'),scope?.innerText?.slice(0,6000)||''];
  };
  const actions=[];
  const candidates=[...document.querySelectorAll(selector)], candidateSet=new Set(candidates);
  for (const e of document.querySelectorAll('body *')) {
    if (!candidateSet.has(e) && customClickable(e)) {
      candidates.push(e); candidateSet.add(e);
    }
  }
  for (const e of candidates) {
    if (!safe(e) || !visible(e) || e.matches(':disabled') || e.closest('[aria-disabled="true"]')) continue;
    const r=e.getBoundingClientRect(), x=r.x+r.width/2, y=r.y+r.height/2, rname=role(e);
    if (!rname || r.width<=0 || r.height<=0 || x<0 || y<0 || x>=innerWidth || y>=innerHeight) continue;
    if (!e.matches(selector) && !e.contains(document.elementFromPoint(x,y))) continue;
    if (rname==='gridcell' && e.querySelector('button,[role="button"]')) continue;
    const base={node:identity(e),role:rname,label:name(e)||rname,
      rect:{x:r.x,y:r.y,w:r.width,h:r.height}};
    for (const key of ['checked','selected','expanded']) {
      const value=e.getAttribute('aria-'+key);
      if (value!==null) base[key]=value;
    }
    if (['checkbox','radio'].includes(e.type)) base.checked=String(e.checked);
    if (e.tagName==='SELECT') {
      for (const o of e.options) if (!o.selected && !o.disabled && !o.closest('optgroup[disabled]'))
        actions.push({...base,kind:'select',value:o.value,
          current_value:[...e.selectedOptions].map(o=>o.label).join(', '),label:base.label+' → '+o.label});
    } else {
      const editable=!e.readOnly && e.getAttribute('aria-readonly')!=='true' &&
        (['textbox','searchbox','spinbutton'].includes(rname) ||
          (rname==='combobox' && ['INPUT','TEXTAREA'].includes(e.tagName)));
      const value='value' in e ? String(e.value) :
        e.isContentEditable || rname==='combobox' ? e.innerText.trim() : '';
      actions.push({...base,kind:editable?'fill':'click',value});
      if (editable) actions.push({...base,kind:'click',value,label:'Open '+base.label});
    }
  }
  const words=[], walker=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);
  const range=document.createRange(); let node,length=0;
  while ((node=walker.nextNode()) && length<6000) {
    const value=node.textContent.trim(), parent=node.parentElement;
    if (!value || !parent || parent.closest('script,style,noscript,template') || !visible(parent)) continue;
    range.selectNodeContents(node); const r=range.getBoundingClientRect();
    if (r.width>0 && r.height>0 && r.bottom>0 && r.top<innerHeight && r.right>0 && r.left<innerWidth) {
      words.push(value); length+=value.length;
    }
  }
  const text=words.join('\n').slice(0,6000), height=document.documentElement.scrollHeight;
  const page_key=cache.pageKey(), guards={};
  for (const a of actions) if (!(a.node in guards)) guards[a.node]=cache.guard(cache.nodes.get(a.node));
  // Compare meaning and identity. Geometry is always resolved and hit-tested just before input.
  const semantics=actions.map(({rect,...action})=>action);
  const marker=[performance.timeOrigin,location.href,scrollX,scrollY,innerWidth,innerHeight,
    document.title,text,semantics,page_key[6]];
  const omitted_actions=Math.max(0,actions.length-250);
  actions.splice(250);
  actions.forEach((a,i)=>a.id='e'+(i+1));
  if (scrollY+innerHeight<height-2) actions.push({id:'scroll_down',kind:'scroll',label:'Scroll down',delta:560});
  if (scrollY>0) actions.push({id:'scroll_up',kind:'scroll',label:'Scroll up',delta:-560});
  actions.push({id:'wait',kind:'wait',label:'Wait for the page to update'});
  return {url:location.href,title:document.title,w:innerWidth,h:innerHeight,text,
    scroll:{y:scrollY,height},actions,marker,page_key,guards,omitted_actions};
})()
