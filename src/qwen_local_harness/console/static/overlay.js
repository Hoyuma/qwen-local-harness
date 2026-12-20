// The source raster and every exported anchor share the same post-rotation page coordinates.
const clamp = (n,a,b)=>Math.max(a,Math.min(b,n));
function download(blob,name) {
  const a=document.createElement("a");
  a.href=URL.createObjectURL(blob);a.download=name;a.click();
  setTimeout(()=>URL.revokeObjectURL(a.href),60000);
}
function decode(value,type) {
  return new Blob([Uint8Array.from(atob(value),c=>c.charCodeAt(0))],{type});
}

function markMetrics(ctx,p) {
  // Measure at a large size so integer glyph bounds do not round away staff-space fractions.
  ctx.font=p.type==="dynamics"?"bold italic 280px serif":"180px serif";
  ctx.textBaseline="middle";ctx.textAlign="center";
  return ctx.measureText(p.text);
}

function glyph(ctx,p,x,y,s,count) {
  ctx.save();
  ctx.translate(x,y);ctx.scale(s,s);
  ctx.textBaseline="middle";ctx.textAlign="center";
  if (p.kind==="mark" || p.kind==="extra") {
    ctx.scale((p.scale||1)*(p.aspect||1)/100,(p.scale||1)/100);
    const m=markMetrics(ctx,p);
    const cx=(m.actualBoundingBoxLeft-m.actualBoundingBoxRight)/2;
    const cy=(m.actualBoundingBoxAscent-m.actualBoundingBoxDescent)/2;
    ctx.fillText(p.text,cx,cy);
    if(p.type==="rehearsal") {
      const w=m.width+100;
      ctx.lineWidth=13;ctx.strokeRect(-w/2,-130,w,260);
    }
  } else if (p.kind==="rest") {
    if (count>1) {
      ctx.fillRect(-2,-.36,4,.72);
      for(const a of [-2,2]) ctx.fillRect(a,-1,.15,2);
      ctx.font="bold 2px serif";ctx.fillText(count,0,-3.4);
    } else if (["whole","half"].includes(p.type)) ctx.fillRect(-.65,-.28,1.3,.56);
    else {
      ctx.font="3px 'Segoe UI Symbol',serif";
      ctx.fillText(({"eighth":"𝄾","16th":"𝄿","32nd":"𝅀"})[p.type] || "𝄽",0,0);
    }
  } else {
    const whole=p.type==="whole", open=whole || p.type==="half";
    const down=p.stem==="down" || (!p.stem && p.v<2);
    ctx.lineWidth=.19;
    ctx.beginPath();ctx.ellipse(0,0,whole ? .73 : .62,open ? .39 : .46,whole?0:-.38,0,Math.PI*2);
    if(open) ctx.stroke();else ctx.fill();
    if (!whole && p.stem!=="none") {
      const d=down?1:-1;
      ctx.fillRect(-.55*d-.065,0,.13,3.5*d);
      const flags=["eighth","16th","32nd","64th"].indexOf(p.type)+1;
      for(let i=0;i<flags;i++) {
        const bottom=d*(3.5-i*.65);
        ctx.beginPath();ctx.moveTo(-.55*d,bottom);ctx.quadraticCurveTo(1,bottom-d,.65,bottom-1.6*d);ctx.stroke();
      }
    }
    if(p.accidental) {
      ctx.font="2.6px serif";
      ctx.fillText(({sharp:"♯",flat:"♭",natural:"♮"})[p.accidental] || p.accidental,-1.4,0);
    }
    for(let i=0;i<Math.min(p.dots,4);i++) {
      ctx.beginPath();ctx.arc(1.05+i*.45,0,.14,0,Math.PI*2);ctx.fill();
    }
  }
  ctx.restore();
}

export function overlayEditor({el,link,select,count,request}) {
  const node=el("dialog",{class:"score-overlay","aria-label":"原譜に重ねて調整"});
  const canvas=el("canvas",{tabindex:0,"aria-label":"位置調整。対象を選択し矢印キーで移動"});
  const ctx=canvas.getContext("2d");
  const info=el("span",{class:"small"}),status=el("span",{role:"status"});
  const field=el("input",{type:"number",min:1,max:count,value:1,"aria-label":"位置調整の通し番号"});
  const alpha=el("input",{type:"range",min:0,max:100,value:72,"aria-label":"重ねる濃さ"});
  const mode=select("表示する層",["重ねる","原譜のみ","打ち込みのみ"]);
  const scale=select("表示範囲",["小節","段","ページ"]);
  const objects=select("調整する位置",[]);
  const tools=el("fieldset",{});
  const save=link("位置を保存",()=>run(commit));
  const undo=link("元に戻す",()=>{
    const before=history.pop();
    if (!before) return;
    page=before.page;
    changes.clear();for(const i of before.changes) changes.add(i);
    choose(before.index,before.selected);
  });
  const changes=new Set(),history=[];
  let bitmap,page=[],index=0,token,frame,drag,targets,loading=false;
  const current=()=>page.find(e=>e.index===index);
  const width=()=>bitmap.width,height=()=>bitmap.height;
  const extra=el("input",{type:"text",maxLength:120,placeholder:"Allegro など","aria-label":"補う指示"});
  const add=link("指示を追加",()=>{
    const text=extra.value.trim(),entry=current();
    if(!text) {extra.focus();return;}
    if (/[<>\\{}\x00-\x1f]/.test(text)) {status.textContent="指示には通常の文字を使ってください。";return;}
    const n=entry.points.filter(p=>p.kind==="extra").length;
    if(n>=16) {status.textContent="追加できる指示は1区間16件までです。";return;}
    track();
    const id="x"+(n+1);
    entry.points.push({kind:"extra",type:"words",method:"manual",id,text,u:.25,v:-2,scale:1});
    changes.add(index);extra.value="";choose(index,id);
  });
  const remove=link("追加した指示を削除",()=>{
    track();
    const entry=current();
    entry.points=entry.points.filter(p=>p.id!==objects.value);
    let n=0;
    for(const p of entry.points) if(p.kind==="extra") p.id="x"+(++n);
    changes.add(index);choose(index);
  });
  const size=el("input",{type:"range",min:25,max:400,value:100,"aria-label":"指示の大きさ"});
  size.onpointerdown=track;
  size.onkeydown=track;
  size.oninput=()=>{
    const point=current().points.find(p=>p.id===objects.value);
    point.scale=size.valueAsNumber/100;changes.add(index);draw();
  };
  let boxing=false,corner;
  const box=link("原譜を囲んで合わせる",()=>{
    boxing=!boxing;
    if(boxing) mode.value="重ねる";
    draw();
  });
  function fitInk(a,b) {
    // Inspect only the original pixels. The colored overlay and handles must not affect the fit.
    const x=Math.max(0,Math.floor(Math.min(a.x,b.x))),y=Math.max(0,Math.floor(Math.min(a.y,b.y)));
    const w=Math.min(width(),Math.ceil(Math.max(a.x,b.x)))-x;
    const h=Math.min(height(),Math.ceil(Math.max(a.y,b.y)))-y;
    if(w<2 || h<2 || w*h>4000000) return;
    const crop=el("canvas",{width:w,height:h}).getContext("2d");
    crop.drawImage(bitmap,-x,-y);
    const data=crop.getImageData(0,0,w,h).data;
    let l=w,t=h,r=0,d=0;
    for(let j=0;j<h;j++) for(let i=0;i<w;i++) {
      if(data[(j*w+i)*4]>=150) continue;
      l=Math.min(l,i);t=Math.min(t,j);r=Math.max(r,i+1);d=Math.max(d,j+1);
    }
    const p=current().points.find(p=>p.id===objects.value);
    if(!p || l>=r || t>=d) return;
    const rect=pixels(current().region);
    const m=markMetrics(ctx,p);
    const sy=100*(d-t)/(rect.s*(m.actualBoundingBoxAscent+m.actualBoundingBoxDescent));
    const sx=100*(r-l)/(rect.s*(m.actualBoundingBoxRight+m.actualBoundingBoxLeft));
    if(!Number.isFinite(sx+sy) || !sy) return;
    track();
    p.scale=clamp(sy,.25,4);
    p.aspect=clamp(sx/p.scale,.25,4);
    p.u=clamp((x+(l+r)/2-rect.x)/rect.w,-1,2);
    p.v=clamp((y+(t+d)/2-rect.y)/rect.s,-32,36);
    p.method="manual";changes.add(index);
  }
  function pixels(r) {
    return {x:r.x*width(),w:r.w*width(),y:r.staffTop*height(),s:r.staffSpace*height()};
  }
  function layer(context,handles) {
    context.fillStyle=context.strokeStyle="#702acb";
    for(const entry of page) {
      const {x,w,y,s}=pixels(entry.region);
      for(let i=0;i<5;i++) context.fillRect(x,y+i*s-.05*s,w,.1*s);
      for(const a of entry.systemStart?[x+w]:[x,x+w]) context.fillRect(a-.07*s,y,.14*s,4*s);
      for(const p of entry.points) glyph(context,p,x+w*p.u,y+s*p.v,s,entry.xmlCount);
      if (handles && entry.index===index) {
        targets=[
          ["left",x,y+2*s],["right",x+w,y+2*s],["top",x+w/2,y],["bottom",x+w/2,y+4*s],
          ...entry.points.map(p=>[p.id,x+w*p.u,y+s*p.v])
        ];
      }
    }
  }
  function draw() {
    const {x,w,y,s}=pixels(current().region);
    ctx.setTransform(1,0,0,1,0,0);
    ctx.fillStyle="white";ctx.fillRect(0,0,canvas.width,canvas.height);
    ctx.setTransform(frame.k,0,0,frame.k,-frame.x*frame.k,-frame.y*frame.k);
    if (mode.value!=="打ち込みのみ") ctx.drawImage(bitmap,0,0);
    targets=[];
    if (mode.value!=="原譜のみ") {
      ctx.globalAlpha=mode.value==="重ねる"?alpha.value/100:1;
      layer(ctx,true);
      ctx.globalAlpha=1;
      ctx.strokeStyle="#007c80";ctx.lineWidth=1.7/frame.k;
      ctx.setLineDash([6/frame.k,4/frame.k]);ctx.strokeRect(x,y-s,w,6*s);ctx.setLineDash([]);
      for (const [name,a,b] of targets) {
        if(name===objects.value) {
          ctx.beginPath();ctx.arc(a,b,Math.max(.85*s,7/frame.k),0,Math.PI*2);ctx.stroke();
        } else if(["left","right","top","bottom"].includes(name)) {
          const size=9/frame.k;ctx.fillStyle="#007c80";ctx.fillRect(a-size/2,b-size/2,size,size);
        }
      }
    }
    const p=current().points.find(p=>p.id===objects.value);
    remove.hidden=p?.kind!=="extra";
    box.hidden=!(p?.kind==="extra" || p?.kind==="mark");
    if(box.hidden || mode.value==="原譜のみ") boxing=false;
    box.textContent=boxing?"囲みを中止":"原譜を囲んで合わせる";
    size.parentElement.hidden=!(p?.kind==="extra" || p?.kind==="mark");
    size.value=(p?.scale||1)*100;
    const source={"omr-x":"横は認識・高さは音高",omr:"認識座標",spacing:"推定",xml:"XMLから推定",estimate:"推定",manual:"手動"};
    info.textContent="原譜 p."+current().region.page+"　幅 "+w.toFixed(1)+" px　"+
      (p?source[p.method]+"　x "+(x+p.u*w).toFixed(1)+"　y "+(y+p.v*s).toFixed(1):"五線間隔 "+s.toFixed(2)+" px");
    save.disabled=!changes.size;undo.disabled=!history.length;
    status.textContent=boxing?"指示だけをドラッグで囲んでください":changes.size?"未保存 "+changes.size+" 区間":"";
  }
  function fit() {
    const {x,w,y,s}=pixels(current().region);
    const full=scale.value==="ページ", single=scale.value==="小節";
    const a=single?Math.max(0,x-5*s):0,b=full?0:Math.max(0,y-9*s);
    const cw=single?Math.min(width(),x+w+5*s)-a:width(),ch=full?height():Math.min(height(),y+12*s)-b;
    const k=Math.min(2400/cw,1600/ch,5);
    canvas.width=Math.ceil(cw*k);canvas.height=Math.ceil(ch*k);
    frame={x:a,y:b,k};draw();
  }
  function choose(i,selected) {
    boxing=false;index=i;field.value=i+1;
    objects.replaceChildren(...[["left","左の小節線"],["right","右の小節線"],["top","五線の高さ"],["bottom","五線の間隔"],
      ...current().points.map(p=>[p.id,(p.kind==="extra"?"追加指示　":p.kind==="mark"?"指示・記号　":p.kind==="rest"?"休符　":"音符　")+p.id+"　"+p.text])]
      .map(([value,text])=>el("option",{value},text)));
    if(selected) objects.value=selected;
    fit();
  }
  async function run(fn) {
    if(loading) return;
    tools.disabled=loading=true;status.textContent="処理中…";
    try {await fn();} catch(e) {status.textContent=e.message;}
    finally {loading=false;tools.disabled=!bitmap;}
  }
  async function commit() {
    if(!changes.size) return;
    const result=await request("overlay_save",{token,changes:page.filter(e=>changes.has(e.index)).map(e=>({
      index:e.index,region:e.region,points:e.points.map(({id,u,v,scale,aspect,text,kind})=>({id,u,v,scale,aspect,text:kind==="extra"?text:undefined}))
    }))});
    token=result.token;changes.clear();history.length=0;draw();status.textContent="保存しました";
  }
  function go(i) {
    field.value=index+1;
    if (!Number.isInteger(i)||i<0||i>=count) return;
    if(page.some(e=>e.index===i)) {choose(i);return;}
    run(async()=>{
      await commit();
      const r=await request("overlay",{index:i});
      const next=await createImageBitmap(decode(r.image,"image/png"));
      if (!node.open) {next.close();return;}
      bitmap?.close();bitmap=next;page=r.intervals;token=r.token;history.length=0;
      choose(i);
    });
  }
  function track() {
    history.push({page:structuredClone(page),index,changes:[...changes],selected:objects.value});
    if(history.length>30) history.shift();
  }
  function shift(dx,dy) {
    const e=current(),r=e.region,{x,w,y,s}=pixels(r);
    const p=e.points.find(p=>p.id===objects.value);
    if(p) {
      const margin=["mark","extra"].includes(p.kind)?1:0;
      p.u=clamp(p.u+dx/w,-margin,1+margin);p.v=clamp(p.v+dy/s,-32,36);p.method="manual";
    } else if(objects.value==="top") r.staffTop=clamp(y+dy,0,height()-4*s)/height();
    else if(objects.value==="bottom") r.staffSpace=clamp(s+dy/4,1,(height()-y)/4)/height();
    else {
      const left=objects.value==="left";
      const other=page.find(b=>b.index===index+(left?-1:1));
      const shared=other && !(left?e:other).systemStart;
      const adjacent=shared?pixels(other.region):null;
      const limit=left?x:x+w;
      const pos=clamp(limit+dx,left?(shared?adjacent.x+2:0):x+2,
        left?x+w-2:(shared?adjacent.x+adjacent.w-2:width()));
      if(left) {r.x=pos/width();r.w=(x+w-pos)/width();} else r.w=(pos-x)/width();
      if(shared) {
        if(left) other.region.w=(pos-adjacent.x)/width();
        else {other.region.x=pos/width();other.region.w=(adjacent.x+adjacent.w-pos)/width();}
        changes.add(other.index);
      }
    }
    changes.add(index);draw();
  }
  function cursor(event) {
    const b=canvas.getBoundingClientRect();
    return {x:frame.x+(event.clientX-b.left)*canvas.width/b.width/frame.k,
            y:frame.y+(event.clientY-b.top)*canvas.height/b.height/frame.k};
  }
  canvas.onpointerdown=e=>{
    if(loading||!targets?.length) return;
    const pt=cursor(e),dist=([,x,y])=>Math.hypot(x-pt.x,y-pt.y);
    if(boxing) {canvas.setPointerCapture(e.pointerId);corner=pt;return;}
    const t=targets.slice().sort((a,b)=>dist(a)-dist(b))[0];
    if(dist(t)>Math.max(pixels(current().region).s,12*canvas.width/canvas.clientWidth/frame.k)) return;
    objects.value=t[0];canvas.setPointerCapture(e.pointerId);drag=pt;track();draw();
  };
  canvas.onpointermove=e=>{
    if(corner) {
      draw();
      const p=cursor(e);ctx.strokeRect(corner.x,corner.y,p.x-corner.x,p.y-corner.y);
      return;
    }
    if(!drag||loading) return;
    const p=cursor(e);shift(p.x-drag.x,p.y-drag.y);drag=p;
  };
  canvas.onpointerup=e=>{
    if(!corner) return;
    fitInk(corner,cursor(e));corner=null;boxing=false;draw();
  };
  canvas.onlostpointercapture=()=>{drag=corner=null;};
  canvas.onkeydown=e=>{
    const delta={ArrowRight:[1,0],ArrowLeft:[-1,0],ArrowUp:[0,-1],ArrowDown:[0,1]}[e.key];
    if (!delta||loading||!targets?.length) return;
    e.preventDefault();track();shift(...delta.map(x=>x*(e.shiftKey ? .1 : 1)));
  };
  mode.onchange=objects.onchange=alpha.oninput=()=>{if(bitmap) draw();};
  scale.onchange=()=>{if(bitmap) fit();};
  function close() {
    if(loading || changes.size && !confirm("保存していない位置調整を破棄しますか？")) return;
    node.close();extra.value="";boxing=false;bitmap?.close();bitmap=null;page=[];changes.clear();history.length=0;canvas.width=0;
  }
  node.oncancel=e=>{e.preventDefault();close();};
  const zip=link("全譜のXML・座標を保存",()=>run(async()=>{
    await commit();
    const r=await request("overlay_export",{token});
    download(decode(r.zip,"application/zip"),"score-alignment.zip");status.textContent="書き出しました";
  }));
  const png=link("透明PNG",()=>{
    const out=el("canvas",{width:width(),height:height()});
    layer(out.getContext("2d"),false);
    const name="overlay-p"+current().region.page+".png";
    out.toBlob(blob=>{if(blob) download(blob,name);else status.textContent="画像を作成できません";});
  });
  tools.append(el("div",{class:"toolbar"},link("前の小節",()=>go(index-1)),"通し",field,"/ "+count,
      link("表示",()=>go(field.valueAsNumber-1)),link("次の小節",()=>go(index+1)),scale,mode,"濃さ",alpha),
    el("div",{class:"score-stage"},canvas),
    el("div",{class:"toolbar"},objects,el("label",{},"大きさ",size),box,remove,info,undo,save),
    el("div",{class:"toolbar"},extra,add,png,zip),
    el("small",{},"紫は位置確認用の簡易描画です。調整と追加指示はこの版の重ね合わせと書き出しに反映します。枠・音符・記号をドラッグするか、図にフォーカスして矢印キーで1 px、Shift併用で0.1 px移動します。別ページへの移動と全譜の書き出し時にも保存します。"));
  node.onpaste=e=>e.stopPropagation();
  node.append(el("div",{class:"toolbar"},el("strong",{},"原譜に重ねて調整"),status,link("閉じる",close)),tools);
  return {node,open:()=>{node.showModal();go(index);}};
}
