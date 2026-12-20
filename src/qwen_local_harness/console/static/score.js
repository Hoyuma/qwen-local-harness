// Only an opaque job id goes in a chat turn. Never add score data to model context.
const id = () => crypto.randomUUID().replaceAll("-", "");
const tab = sessionStorage.getItem("score-tab") || id();
sessionStorage.setItem("score-tab", tab);
const submissions = new WeakSet();
const latest = new WeakMap();
const normalized = value => value.normalize("NFKC").replace(/\s/g, "").toLowerCase();
const pitchRequest = value => /^第?\d{1,4}小節目?(?:の(?:先頭|\d+音目))?は(?:ド|レ|ミ|ファ|ソ|ラ|シ|[a-g])[#♯♭b]?[0-8]?[。!]?$/.test(normalized(value));
const rangeRequest = value => /\d小節/.test(normalized(value)) &&
  /直し|修正|見比べ|照合|校正|見直|補[っ正]|確認して|付けて|つけて|訂正|読み直|チェックして/.test(value);
export const scoreIntent = value => /^(?:この)?(?:楽譜を)?(?:musescoreに)?(?:打ち込|打ちこ|うちこ)んで(?:ください)?[!。?、.]*$/.test(normalized(value));

function markLabel(mark) {
  const [kind,value,n,normal]=mark.split(":");
  switch(kind) {
    case "rehearsal": return "練習記号［"+value+"］";
    case "words": return value;
    case "tempo": return value.replace("quarter","♩").replace("eighth","♪").replace("half","二分音符").replace(".=","・＝");
    case "tuplet": return n+"連符（"+normal+"音分）";
    case "trill": return value+"音目にトリル";
    case "pair": return "二音トレモロ（"+n+"本線）";
    case "tremolo": return "トレモロ（"+n+"本線）";
    case "repeat": return value==="forward"?"反復開始":"反復終了";
    case "segno": return "セーニョ";
    case "coda": return "コーダ";
    default: return mark;
  }
}

export function scoreUI({el,link,select,control,attachments,saveChat,render,current}) {
  const request = (target, job, action, extra={}) => control("score", {
    action, job, tab, chat:target.id.replaceAll("-", ""), mode:target.settings.mode,
    temporary:target.temporary, ...extra
  });
  const allowed = target => ["ask","full"].includes(target.settings.mode);
  const permission = "楽譜を保存し MuseScore で開くには、下の「ツールと権限」で「確認して実行」を選択してください。";
  function options(target, file) {
    const panel = el("div",{class:"score-options"});
    const controls = el("div",{class:"toolbar"});
    if (file.type === "application/pdf") {
      controls.append(el("label",{}, "ページ ",
        el("input",{type:"text",size:13,placeholder:"全ページ / 2-4",value:file.pages || "",
          oninput:e=>{ file.pages=e.target.value.trim(); }})));
    }
    const out = el("div",{role:"status"});
    const diagnose = link("変換ソフトを診断", async () => {
      if (!allowed(target)) { out.textContent=permission; return; }
      diagnose.disabled=true;
      out.textContent="確認中…";
      try {
        const result=await request(target,file.id,"diagnose");
        out.replaceChildren();
        for (const name of ["audiveris","musescore"]) {
          const apps=result[name];
          if (!apps.length) { out.append(name+" が見つかりません。"); continue; }
          const choices=select(name,apps.map(app=>[app.id,app.label]),file.choices[name] || apps[0].id);
          choices.onchange=()=>{ file.choices[name]=choices.value; };
          choices.onchange();
          out.append(choices);
        }
        if (!result.pdf) out.append("PDF には pypdfium2 が必要です。");
      } catch(e) { out.textContent=e.message; }
      finally { diagnose.disabled=false; }
    });
    controls.append(link("楽譜として打ち込む",()=>send(target,file,true)),diagnose);
    panel.append(controls,el("small",{},"PDFは自動で分けて全範囲を処理します。このPC内で処理し、完了時に MuseScore で開きます。原譜と中間版は",
      target.temporary?"一時会話でも最長24時間が目安です。":"30日間が目安です。","編集用コピーは残ります。"),out);
    return panel;
  }

  async function send(target, file, button=false) {
    if (submissions.has(target) || target!==current()) return;
    if (!file) { alert("このメッセージに楽譜を添付してください。"); return; }
    if (!allowed(target)) { alert(permission); return; }
    submissions.add(target);
    try {
      const result=await request(target,file.id,"start",{prompt:button?"":target.draft,button,
        pages:file.pages || "",pdf:file.pdf,url:file.url,choices:file.choices});
      if (!target.turns.some(t=>t.score===result.job)) {
        target.turns.push({score:result.job,prompt:"楽譜の打ち込み",answers:[],pick:null});
      }
      if (attachments.get(target)===file) attachments.delete(target);
      target.draft="";
      await saveChat(target);
      if (target===current()) render();
    } catch(e) { alert(e.message); }
    finally { submissions.delete(target); }
  }

  function intercept(target,file) {
    if (scoreIntent(target.draft)) { send(target,file); return true; }
    if (file?.type==="application/pdf") {
      alert("PDF は楽譜の打ち込み専用です。「打ち込んで」と送るか、添付欄のボタンを押してください。");
      return true;
    }
    if (file?.size>4194304) { alert("通常の画像質問は4 MiBまでです。"); return true; }
    const jobs=target.turns.filter(t=>t.score);
    if (!file && jobs.length && (pitchRequest(target.draft) || rangeRequest(target.draft))) {
      if (jobs.length!==1) { alert("対象の楽譜カードの「修正を指定」から入力してください。"); return true; }
      const submit=latest.get(jobs[0]);
      if (submit) submit(target.draft);
      else alert("処理の完了と権限を確認してください。");
      return true;
    }
    return false;
  }

  function card(target,turn) {
    const job=turn.score, node=el("section",{class:"card score-job"});
    const body=el("div",{}), error=el("p",{role:"alert",class:"score-error"});
    node.append(el("div",{class:"turn-head"},el("strong",{},"楽譜の打ち込み"),el("small",{},job.slice(0,8))),body,error);
    if (!allowed(target)) { body.textContent=permission;return node; }
    let busy=false, showPlan;
    const live=()=>node.isConnected && current()===target && turn.score===job;
    async function act(action,extra={}) {
      if (!live() || busy) return;
      busy=true;
      try {
        const data=await request(target,job,action,action==="status"?{compact:true}:extra);
        if (!live()) return;
        error.textContent="";
        if (action==="focus_plan") { showPlan(data,extra.text);return; }
        if (data.deleted) {
          target.turns.splice(target.turns.indexOf(turn),1);
          if (target.turns.length) await saveChat(target);
          else if (!target.temporary) await control("delete",{id:target.id,answers:[]});
          render();return;
        }
        if (action==="correct" || action==="focus") {
          if (target.draft===extra.text) target.draft="";
          render();return;
        }
        draw(data);
      } catch(e) {
        error.textContent=e.message;
        if (action==="status") {
          body.replaceChildren(link("再読み込み",()=>act("status")));
          if (!target.temporary) body.append(link("サービス再起動後の版を復元",()=>act("restore")));
        }
      } finally { busy=false; }
    }
    function draw(s) {
      latest.delete(turn);
      const version={serial:s.serial,best:s.best};
      const button=(label,op,args={})=>link(label,()=>act(op,{...version,...args}));
      const summary = el("div",{class:"score-summary",role:"status"},
        el("strong",{},s.stage), s.page.length?"　原譜 p."+s.page[0]+(s.page.length>1?"–"+s.page.at(-1):""):"",
        s.busy && s.span?.length?"　処理中 p."+[...new Set(s.span)].join("–"):"",
        s.page.length>1 && s.completed_pages!=null ? el("div",{},
          el("progress",{value:s.completed_pages,max:s.page.length,"aria-label":"認識済みページ"}),"　",
          s.completed_pages," / ",s.page.length," ページ処理済み") : null,
        s.skipped?.length?el("p",{},"表紙・空の五線紙と判定し打ち込みから除外　原譜 p.",s.skipped.join(", "),
          "（原本は保持）"):null,
        s.best && s.mapped && s.measures ? el("div",{},
          el("progress",{value:s.measures-s.unchecked,max:s.measures,"aria-label":"画像校正の進み具合"}),"　",
          s.measures-s.unchecked," / ",s.measures," 区間照合済み") : null,
        s.target.length?"　照合中　通し "+s.target.join(", "):"",
        s.layout?.rows?.length?el("div",{},"原譜 ",s.layout.rows.length," 段 ／ 展開後 ",s.layout.total,
          " 小節 ／ 長休符 ",Object.keys(s.layout.rests).length," か所"):null,
        s.focused?.length?el("small",{},"自動で部分再校正　",s.focused.length," 区間"):null,
        el("p",{},s.measures+" 区間 ／ 自動修正 "+s.automatic+" 件 ／ 却下 "+(s.rejected_count ?? s.rejected.length)+" 件 ／ 要確認 "+(s.review_measures ?? s.hold_count ?? s.holds.length)+" 区間"),
        el("small",{},s.vision,"　推論 ",s.calls," 回　未評価 ",s.unchecked," 件　",s.elapsed || 0," 秒　",s.reason));
      const tools=el("div",{class:"toolbar"});
      body.replaceChildren(summary,tools);
      if (s.busy) {
        tools.append(button("キャンセル","cancel",{attempt:s.attempt,operation:s.operation}));
        setTimeout(()=>act("status"),1200);return;
      }
      if (s.best) {
        if (s.mapped && (s.unchecked || ["中断","失敗"].includes(s.stage))) tools.append(button("この版から校正を再開","resume"));
        if (s.mapped && !s.focus) tools.append(button("全区間を精密再校正","recheck"));
        tools.append(button("最良版を開く","open"),button("初版を開く","initial"));
        const editor=el("section",{class:"score-focus",hidden:true});
        const textBox=el("textarea",{rows:2,maxlength:600,"aria-label":"楽譜の修正指示",
          placeholder:"24〜27小節はトレモロだよ、原譜と見比べて直して"});
        const selection=el("div",{});
        textBox.oninput=()=>selection.replaceChildren();
        function submit(text) {
          if (s.focus) { error.textContent="表示中の部分校正を採用または終了してから次の指示を入力してください。";return; }
          if (pitchRequest(text)) return act("correct",{...version,text});
          editor.hidden=false;
          textBox.value=text;
          selection.replaceChildren();
          editor.scrollIntoView({block:"nearest"});
          if (text.trim()) act("focus_plan",{...version,text});
          else textBox.focus();
        }
        if (!s.focus) tools.append(link("修正を指定",()=>submit("")));
        latest.set(turn,submit);
        editor.append(el("strong",{},"原譜を見ながら部分校正"),
          el("p",{class:"small"},"原譜の小節番号、または「通し25〜28小節」と修正内容を入力してください。"),
          textBox,el("div",{class:"toolbar"},link("対象を確認",()=>submit(textBox.value)),
            link("閉じる",()=>{editor.hidden=true;})),selection);
        body.append(editor);
        if (s.accepted) tools.append(button("変更を戻す","undo"));
        const labels={title:"曲名",subtitle:"副題",composer:"作曲",arranger:"編曲",orchestrator:"管弦楽法",lyricist:"作詞"};
        if (s.metadata && Object.keys(s.metadata).length) body.append(el("dl",{class:"score-credits"},
          ...Object.entries(labels).filter(([k])=>s.metadata[k]).map(([k,v])=>el("div",{},el("dt",{},v),el("dd",{},s.metadata[k])))));
        body.append(el("p",{class:"muted small"},"最良版 ",s.best,"　",
          s.opened?"起動要求済み "+s.opened+"（画面は未確認）。":"未起動。",
          "再度開くと別の編集用コピーを作ります。再校正は保存した最良版が対象です。長休符などで通し番号と原譜の小節番号が異なります。要確認にない区間にも誤りが残ることがあります。"));
        const view=el("div",{class:"score-preview"});
        let generation=0;
        async function inspect(index,candidate=false) {
          const token=++generation;
          try {
            const r=await request(target,job,"preview",{...version,index,candidate});
            if (!live() || token!==generation) return;
            const b=r.bar;
            view.replaceChildren(el("p",{},b.part," ／ 通し ",index+1,"（XML ",b.number,"） ",
              b.rest_count>1?b.rest_count+"小節休み　":"",
              b.clef,"　",b.events.map(e=>e.voice+"声 "+e.pitch+" @"+e.start+" ("+e.duration+")").join("　")));
            if (b.marks?.length) view.append(el("p",{},b.marks.map(markLabel).join("　")));
            if (!r.image) { view.append("原譜との位置対応を確定できません。");return; }
            const blob=new Blob([Uint8Array.from(atob(r.image),c=>c.charCodeAt(0))],{type:"image/png"});
            const bitmap=await createImageBitmap(blob);
            if (token!==generation) { bitmap.close();return; }
            const canvas=el("canvas",{width:bitmap.width,height:bitmap.height});
            canvas.getContext("2d").drawImage(bitmap,0,0);
            bitmap.close();
            const caption=(r.stacked?"上　原譜　／　下　":"左　原譜　／　右　")+(candidate?"修正案":"最良版");
            const frame=el("div",{class:"score-image"},canvas);
            const toggle=link("拡大",()=>{
              const zoomed=canvas.classList.toggle("zoom");
              toggle.textContent=zoomed?"縮小":"拡大";
              if (!zoomed) frame.scrollTo(0,0);
            });
            canvas.style.setProperty("--zoom-size",Math.min(1800,canvas.width*2)+"px");
            canvas.onclick=()=>toggle.click();
            view.append(el("div",{class:"toolbar"},el("small",{},caption),toggle),frame);
          } catch(e) { error.textContent=e.message; }
        }
        const panel=el("details",{},el("summary",{},"要確認・小節を比較（"+s.holds.length+"件）"));
        const field=el("input",{type:"number",min:1,max:s.measures,value:(s.holds[0]?.index||0)+1});
        let nextCandidate=false;
        function show(index,candidate=false) {
          field.value=index+1;
          if (!panel.open) {
            nextCandidate=candidate;panel.open=true;
          } else inspect(index,candidate);
          panel.scrollIntoView({block:"nearest"});
        }
        const jump=index=>link("通し "+(index+1),()=>show(index));
        showPlan=(plan,text)=>{
          if (textBox.value!==text) return;
          const input=(value,label)=>el("input",{type:"number",min:1,max:s.measures,value,"aria-label":label});
          const first=input(plan.start,"開始の通し番号"),last=input(plan.end,"終了の通し番号");
          const status=el("div",{role:"status"});
          const run=link("この範囲だけQwenで校正",()=>act("focus",{...version,text,
            start:first.valueAsNumber,end:last.valueAsNumber}));
          function refresh() {
            const a=first.valueAsNumber,b=last.valueAsNumber;
            run.disabled=!(Number.isInteger(a)&&Number.isInteger(b)&&a>0&&a<=b&&b<=s.measures);
            if (run.disabled) {status.textContent="原譜で位置を確認し、通し番号を指定してください。";return;}
            status.replaceChildren(el("p",{},"対象 "+(b-a+1)+" 区間　XML "+plan.numbers[a-1]+" 〜 "+plan.numbers[b-1]),
              el("div",{class:"toolbar"},link("先頭の原譜を確認",()=>show(a-1)),
                a===b?null:link("末尾の原譜を確認",()=>show(b-1))));
          }
          first.oninput=last.oninput=refresh;
          selection.replaceChildren(el("strong",{},plan.mode+" "+plan.first+" 〜 "+plan.last+" 小節"),
            el("p",{},"通し番号は推定を含みます。弱起・長休符・練習番号によるずれを確認してください。"),
            el("small",{},plan.anchors.map(([i,n])=>"練習 "+n+" → 通し "+i).join("　")),
            el("div",{class:"toolbar"},"通し",first,"〜",last),status,run);
          refresh();selection.scrollIntoView({block:"nearest"});
        };
        if (s.focus) {
          const result=el("section",{class:"score-focus"},el("strong",{},"部分校正　通し "+s.focus.start+" 〜 "+s.focus.end),
            el("p",{},"採用するまで最良版は変わりません。括弧内は四分音符を1とした音の長さです。"));
          for (const row of s.focus.changes) result.append(el("div",{class:"score-issue"},
            el("div",{class:"toolbar"},jump(row.index),link("原譜と修正案",()=>show(row.index,true)),
            row.marks.map(markLabel).join("　")),row.removed?el("strong",{},"音数が減ります　"):null,
            row.before+" → "+row.after));
          const messages=new Map();
          for (const {index,reason} of s.focus.messages) {
            if (!messages.has(reason)) messages.set(reason,[]);
            messages.get(reason).push(jump(index));
          }
          for (const [reason,links] of messages) result.append(el("div",{class:"toolbar"},...links,reason));
          result.append(el("div",{class:"toolbar"},s.focus.changes.length?button("この修正案を採用","focus_accept"):null,
            button(s.focus.changes.length?"見送る":"閉じる","focus_discard")));
          body.append(result);
        }
        const gaps=s.holds.filter(h=>h.gap);
        if (gaps.length) {
          const priority=el("details",{},el("summary",{},"音抜け検査の要確認（"+gaps.length+"件）"));
          for (const h of gaps) priority.append(el("div",{},jump(h.index),"　",h.reason));
          body.append(priority);
        }
        if (s.layout && Object.keys(s.layout.rests).length) {
          const rests=el("details",{},el("summary",{},"長休符を確認"));
          for (const [i,count] of Object.entries(s.layout.rests)) rests.append(el("div",{},jump(Number(i)),"　",count,"小節休み"));
          body.append(rests);
        }
        if (s.directed?.length) {
          const history=el("details",{},el("summary",{},"採用した部分校正"));
          for (const row of s.directed) history.append(el("div",{},jump(row.index),"　",row.marks.map(markLabel).join("　")));
          body.append(history);
        }
        if (s.changes?.length) {
          const changes=el("details",{},el("summary",{},"自動補完した音符・記号・練習番号"));
          for (const {index,marks} of s.changes) changes.append(el("div",{},
            jump(index),"　",marks.map(markLabel).join("　")));
          body.append(changes);
        }
        panel.append(el("div",{class:"toolbar"},field,link("小節を表示",()=>inspect(Number(field.value)-1))),view);
        panel.ontoggle=()=>{if(panel.open)inspect(Number(field.value)-1,nextCandidate);nextCandidate=false;};
        const issues=el("div",{});
        panel.append(issues);
        function showIssues(start) {
          const end=Math.min(start+50,s.holds.length);
          issues.replaceChildren();
          if (s.holds.length>50) {
            const nav=el("div",{class:"toolbar"},(start+1)+"–"+end+" / "+s.holds.length+" 件");
            if (start) nav.append(link("前の50件",()=>showIssues(start-50)));
            if (end<s.holds.length) nav.append(link("次の50件",()=>showIssues(end)));
            issues.append(nav);
          }
          for (let item=start;item<end;item++) {
            const h=s.holds[item];
            const p=h.proposal;
            const row=el("div",{class:"score-issue"},link((h.index+1)+"小節目",()=>{field.value=h.index+1;inspect(h.index);}),
              h.deferred?" 保留中 ":" ",h.reason,p?"　"+p.event_id+" "+p.before+" → "+p.after+"　"+p.evidence:"");
            const choices=el("div",{class:"toolbar"});
            if (p?.revision===s.best && s.mapped) choices.append(button("候補を採用","apply",{item}));
            choices.append(button("現状維持","keep",{item}),button("保留","defer",{item}));
            row.append(choices);issues.append(row);
          }
        }
        showIssues(0);
        for (const issue of s.rejected) panel.append(el("p", {class:"muted small"}, "却下　",issue.index+1,"小節目付近　",issue.reason));
        if (s.checked.length) panel.append(el("small",{},"画像校正の通し番号　"+s.checked.join(", ")));
        body.append(panel);
      } else if (["失敗","中断"].includes(s.stage)) tools.append(button("再試行","retry"));
      tools.append(link("楽譜データを削除",()=>{
        if (confirm("管理中の原譜・中間版・最良版を削除します。編集用コピーは残ります。")) act("delete",version);
      }));
    }
    setTimeout(()=>act("status"),0);
    return node;
  }
  return {options,intercept,card};
}
