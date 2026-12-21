#!/usr/bin/env python3
"""Universal sync: merge prompt cases from public upstream repos listed in sources.yml.

Auto-detects JSON structures (list, dict-wrapped arrays, JSONL, one-file-per-case)
and maps loose field names into a unified case. Dedupes by normalized prompt
fingerprint / status id / shingle similarity. Adds NEW cases only, never wipes.
Writes data/cases.json, data/sync-report.json, SYNCED_CASES.md and refreshes the
README block between <!-- SYNC:START/END --> markers.
"""
import datetime, glob, hashlib, json, os, re, subprocess, sys, traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data", "cases.json")
REMOVED = os.path.join(ROOT, "data", "removed.json")
INDEX = os.path.join(ROOT, "SYNCED_CASES.md")
README = os.path.join(ROOT, "README.md")
CFG = os.path.join(ROOT, "config.json")
TODAY = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d")
LOG = []
SEC_START, SEC_END = "<!-- SYNC:START -->", "<!-- SYNC:END -->"

def cfg():
    c = json.load(open(CFG, encoding="utf-8"))
    return c["repo_name"], c["model"]

def log(m):
    LOG.append(m); print(m, flush=True)

def load_sources(path):
    out, cur = [], None
    for raw in open(path, encoding="utf-8"):
        line = raw.rstrip("\n")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.match(r"^(-\s+|\s+)([A-Za-z_]+):\s*(.*)$", line)
        if not m: continue
        if m.group(1).startswith("-"):
            cur = {}; out.append(cur)
        if cur is not None:
            cur[m.group(2)] = m.group(3).strip().strip('"')
    return out

def norm(t):
    t = (t or "").lower()
    t = re.sub(r"\{argument name=\"[^\"]*\" default=\"([^\"]*)\"\}", r"\1", t)
    t = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()

def fp(t):
    n = norm(t); return hashlib.sha1(n.encode()).hexdigest()[:16] if len(n) >= 20 else None

def shingles(t, k=4):
    w = norm(t).split()
    return set(w) if len(w) < k else {" ".join(w[i:i+k]) for i in range(len(w)-k+1)}

def jaccard(a,b):
    return 0.0 if not a or not b else len(a&b)/len(a|b)

STATUS_RE = re.compile(r"(?:x|twitter)\.com/[^/\s]+/status(?:es)?/(\d+)")
def status_id(u):
    m = STATUS_RE.search(u if isinstance(u,str) else ""); return m.group(1) if m else None

def _scalar(v):
    """Extract a scalar, resolving multilingual dicts (zh -> en -> any)."""
    if isinstance(v,(str,int,float)):
        return v if str(v).strip() else None
    if isinstance(v,dict):
        for k in ("zh","zh-CN","zh_CN","en","ja","ko","title","text","url","src"):
            if k in v:
                s=_scalar(v[k])
                if s: return s
        for vv in v.values():
            s=_scalar(vv)
            if s: return s
    return None

def g(d, *keys):
    """First non-empty scalar among keys; resolves nested multilingual dicts."""
    for k in keys:
        if "." in k:
            cur=d; ok=True
            for part in k.split("."):
                if isinstance(cur,dict) and part in cur: cur=cur[part]
                else: ok=False; break
            if ok:
                s=_scalar(cur)
                if s: return s
        else:
            s=_scalar(d.get(k))
            if s: return s
    return None

def first_url(*vals):
    for v in vals:
        if isinstance(v,str):
            v=v.strip()
            if v.startswith("//"): return "https:"+v
            if v.startswith("http://"): return "https://"+v[7:]
            if v.startswith("https://"): return v
        elif isinstance(v,dict):
            for k in ("url","src","uri","href"):
                if isinstance(v.get(k),str) and v[k].startswith("http"): return v[k]
    return None

def first_list(v, keys):
    if isinstance(v,list): return v
    if isinstance(v,dict):
        for k in keys:
            if isinstance(v.get(k),list): return v[k]
    return []

def deep_arrays(obj, keys=("items","cases","prompts","use_cases","useCases","entries","showcases","data","results","examples","gallery")):
    """Yield (list_of_dicts) candidates found anywhere in a parsed JSON object."""
    found=[]
    def walk(o, depth=0):
        if depth>4: return
        if isinstance(o,list):
            if o and all(isinstance(x,dict) for x in o): found.append(o)
            for x in o[:3]:
                if isinstance(x,dict): walk(x, depth+1)
        elif isinstance(o,dict):
            for k in keys:
                if k in o and isinstance(o[k],list) and o[k] and isinstance(o[k][0],dict):
                    found.append(o[k])
            for v in o.values():
                if isinstance(v,dict): walk(v, depth+1)
    walk(obj)
    return found

def promptish(d):
    return bool(g(d,"prompt","text","prompt_en","prompt_zh","promptText","prompt_source",
                  "prompt_source_zh","prompt_source_en","description","description_zh","content"," ingredients"))

def item(src, model, **kw):
    it={"source":src["id"],"title":None,"title_zh":None,"title_en":None,"summary":None,
        "prompt":None,"category_hint":"","tags":[],"author":None,"author_url":None,
        "source_url":None,"original_url":None,"published_at":None,"video_url":None,
        "poster_url":None,"image":None,"model":model,"duration":None,"ratio":None,
        "full":src["mode"]=="full"}
    it.update({k:v for k,v in kw.items() if v is not None})
    if isinstance(it["tags"],str): it["tags"]=[it["tags"]]
    return it

def map_case(src, model, c, rel):
    title=g(c,"title_zh","titleZh","title","title_en","name","slug")
    prompt=g(c,"prompt","text","prompt_en","prompt_zh","promptText","prompt_source","prompt_source_zh","prompt_source_en")
    ing=c.get("ingredients")
    if not prompt and isinstance(ing,list):
        parts=[g(x,"prompt","text","prompt_en","content") for x in ing if isinstance(x,dict)]
        prompt="\n".join(p for p in parts if p) or None
    author=g(c,"creator_handle","author","creator","authorDisplayName","author_name","authorName")
    au_url=first_url(c.get("author_url"),c.get("authorUrl"),c.get("authorLink"))
    psu=c.get("promptSourceUrls")
    orig=first_url(c.get("sourceUrl"),c.get("source_url"),c.get("original_url"),c.get("url"),
                   c.get("post_url"),c.get("promptSourceUrl"),(psu[0] if isinstance(psu,list) and psu else None),
                   c.get("source",{}).get("url") if isinstance(c.get("source"),dict) else None)
    img=first_url(c.get("poster_url"),c.get("posterUrl"),c.get("image"),c.get("image_url"),
                  c.get("thumbnail"),c.get("img"),c.get("preview_webp"),c.get("localPreview"),
                  c.get("attachment"),c.get("cover"))
    vid=first_url(c.get("video_url"),c.get("videoUrl"),c.get("media_url"),c.get("video"))
    cat=g(c,"category_zh","category_en","category","categoryName") or ""
    return item(src,model,
        title=title, title_zh=g(c,"title_zh","titleZh"), title_en=g(c,"title_en"),
        prompt=prompt, summary=g(c,"summary","description","description_zh","note"),
        category_hint=cat, tags=c.get("tags") or [],
        author=author, author_url=au_url, original_url=orig,
        source_url="https://github.com/%s/blob/main/%s"%(src["repo"],rel),
        video_url=vid, poster_url=img, image=img,
        duration=g(c,"duration","durationSeconds","duration_seconds"),
        ratio=g(c,"aspectRatio","aspect","ratio","size"),
        published_at=g(c,"publishedAt","published_at","date","added_date"))

def _md_images(text):
    """Extract image URLs from markdown (img tags, md images, bare media urls)."""
    urls=[]
    for m in re.finditer(r'<img[^>]+src=["\']([^"\']+)["\']',text,re.I): urls.append(m.group(1))
    for m in re.finditer(r'!\[[^\]]*\]\(([^)]+)\)',text): urls.append(m.group(1))
    for u in re.findall(r'https?://[^\s<>"\']+\.(?:png|jpe?g|webp|gif)(?:\?[^\s<>"\']*)?',text,re.I):
        if 'shields.io' not in u and 'badge' not in u: urls.append(u)
    # github user-attachments media
    for u in re.findall(r'https://github\.com/user-attachments/assets/[a-zA-Z0-9\-]+',text):
        urls.append(u)
    seen=set(); out=[]
    for u in urls:
        u=u.strip()
        if u.startswith('//'): u='https:'+u
        if not u.startswith('http'): continue
        if any(b in u for b in ('img.shields.io','badge','logo','banner','avatar','favicon')): continue
        if u in seen: continue
        seen.add(u); out.append(u)
    return out

def p_markdown(src, d, model):
    """Parse case blocks from README markdown: ###/## heading + code block prompt + image."""
    out=[]
    mds=[]
    for pref in ("README.zh-CN.md","README_zh-CN.md","README.zh.md","README.md"):
        p=os.path.join(d,pref)
        if os.path.isfile(p): mds.append(p); break
    if not mds: return out
    text=open(mds[0],encoding="utf-8",errors="ignore").read()
    rel=os.path.relpath(mds[0],d)
    # split by headings level 2/3
    parts=re.split(r'(?m)^(#{2,3})\s+(.+?)\s*$',text)
    # parts: [pre, ##, title1, body1, ###, title2, body2...]
    i=1
    while i+2 < len(parts):
        hashes=parts[i]; title=parts[i+1].strip(); body=parts[i+2]
        i+=3
        # skip nav/meta headings
        if re.search(r'contents|table of|on this page|introduction|overview|requirement|install|license|faq|disclaimer|changelog|troubleshoot|languages|contribut|usage terms',title,re.I):
            continue
        # find code blocks
        blocks=re.findall(r'\x60\x60\x60[^\n]*\n(.*?)\n\x60\x60\x60',body,re.S)
        prompt=max(blocks,key=len).strip() if blocks else None
        if not prompt or len(prompt)<40: continue
        imgs=_md_images(body)
        # url: first x/twitter status or product link
        m=re.search(r'https?://(?:x|twitter)\.com/[^\s)\]]+/status/\d+',body)
        orig=m.group(0) if m else None
        if not orig:
            mm=re.search(r'https?://[^\s)\]]+',body)
            orig=mm.group(0) if mm else None
        out.append(item(src,model,
            title=title, title_zh=title,
            prompt=prompt, summary=None,
            category_hint=title, tags=[],
            original_url=orig,
            source_url="https://github.com/%s/blob/main/%s"%(src["repo"],rel),
            image=imgs[0] if imgs else None, poster_url=imgs[0] if imgs else None,
            full=True))
    return out

def p_auto(src, d, model):
    out=[]
    # collect candidate case-lists from all json files
    for f in sorted(glob.glob(os.path.join(d,"**","*.json"),recursive=True)):
        if "/.git/" in f: continue
        rel=os.path.relpath(f,d)
        try: obj=json.load(open(f,encoding="utf-8",errors="ignore"))
        except Exception: continue
        arrs=deep_arrays(obj)
        if not arrs and isinstance(obj,dict) and promptish(obj): arrs=[[obj]]
        for arr in arrs:
            for c in arr:
                if isinstance(c,dict) and (promptish(c) or c.get("title") or c.get("name")):
                    it=map_case(src,model,c,rel)
                    if it.get("title") or it.get("prompt"): out.append(it)
    # jsonl
    for f in sorted(glob.glob(os.path.join(d,"**","*.jsonl"),recursive=True)):
        if "/.git/" in f: continue
        rel=os.path.relpath(f,d)
        for line in open(f,encoding="utf-8",errors="ignore"):
            line=line.strip()
            if not line: continue
            try: c=json.loads(line)
            except Exception: continue
            if isinstance(c,dict) and (promptish(c) or c.get("title")):
                it=map_case(src,model,c,rel)
                if it.get("title") or it.get("prompt"): out.append(it)
    # If JSON yielded few cases, augment with markdown README case blocks
    if len(out) < 20:
        try:
            out.extend(p_markdown(src, d, model))
        except Exception as e:
            log("! markdown parse failed %s: %s"%(src["id"],e))
    # dedupe within source
    seen=set(); uniq=[]
    for it in out:
        k=fp(it["prompt"]) or hashlib.sha1(norm(it.get("title") or "")[:200].encode()).hexdigest()
        if k and k in seen: continue
        seen.add(k); uniq.append(it)
    return uniq

CAT_RULES=[
 ("电影 / 剧情",["cinematic","film","story","drama","电影","剧情","叙事","documentary"]),
 ("广告 / 商业",["commercial","advert","brand","product","广告","商业","带货","品牌","产品"]),
 ("动漫 / 风格化",["anime","stylized","cartoon","pixar","动漫","动画","二次元","卡通","sakuga"]),
 ("运镜 / 动作",["action","camera","motion","chase","运镜","动作","打戏","追逐","镜头"]),
 ("人像 / 角色",["portrait","character","人物","角色","人像","identity","consistency"]),
 ("特效 / 实验",["vfx","effect","experimental","特效","实验","transformation","surreal"]),
 ("海报 / 设计",["poster","design","layout","typography","海报","设计","排版","logo","矢量","svg"]),
 ("生活 / UGC",["lifestyle","vlog","selfie","生活","日常","治愈","healing"]),
 ("音乐 / MV",["music","mv","dance","song","音乐","舞蹈","beat"]),
 ("提示词工程",["prompt engineering","benchmark","syntax","提示词工程","对比测试"]),
]
def categorize(it):
    hay=" ".join(str(it.get(k) or "") for k in ("title","title_zh","summary","category_hint","prompt")).lower()
    for cat,kws in CAT_RULES:
        if any(k in hay for k in kws): return cat
    return "其他案例"

def fetch(sources, src_dir, do_fetch):
    os.makedirs(src_dir,exist_ok=True)
    for s in sources:
        d=os.path.join(src_dir,s["repo"].replace("/","_")); s["_dir"]=d
        if s["mode"]=="skip": continue
        if do_fetch:
            try:
                if os.path.isdir(os.path.join(d,".git")):
                    subprocess.run(["git","-C",d,"fetch","-q","--depth","1","origin"],check=True,timeout=900)
                    subprocess.run(["git","-C",d,"reset","-q","--hard","FETCH_HEAD"],check=True)
                else:
                    subprocess.run(["git","clone","-q","--depth","1","https://github.com/%s.git"%s["repo"],d],check=True,timeout=900)
            except Exception as e: log("! fetch failed %s: %s"%(s["repo"],e))
        s["_branch"]=s.get("branch","main")

def main():
    REPO_NAME,REPO_MODEL=cfg()
    args=sys.argv[1:]
    src_dir=os.path.join(ROOT,".cache","sources")
    sources=load_sources(os.path.join(ROOT,"sources.yml"))
    fetch(sources,src_dir,"--no-fetch" not in args)
    removed=set(json.load(open(REMOVED))) if os.path.exists(REMOVED) else set()
    db=json.load(open(DATA)) if os.path.exists(DATA) else {"cases":[]}
    cases=db.get("cases",[])
    items,report=[],{}
    for s in sources:
        if s["mode"]=="skip" or not s.get("parser"):
            report[s["id"]]={"status":"skipped"}; continue
        if not os.path.isdir(s.get("_dir","")):
            report[s["id"]]={"status":"error","error":"checkout missing"}; log("! %s checkout missing"%s["id"]); continue
        try:
            got=p_auto(s,s["_dir"],REPO_MODEL)
            for it in got:
                it["license"]=s["license"]
                if s["mode"]=="link-only": it["full"]=False
            items.extend(got)
            report[s["id"]]={"status":"ok","parsed":len(got),"mode":s["mode"]}
            log("%s: parsed %d"%(s["id"],len(got)))
        except Exception as e:
            report[s["id"]]={"status":"error","error":"%s: %s"%(type(e).__name__,e)}; log("! %s: %s"%(s["id"],e)); traceback.print_exc()
    for it in items:
        it["_fp"]=fp(it["prompt"]); it["_sh"]=shingles(it["prompt"]) if it["prompt"] else set(); it["_sid"]=status_id(it["original_url"])
    parent=list(range(len(items)))
    def find(i):
        while parent[i]!=i: parent[i]=parent[parent[i]]; i=parent[i]
        return i
    def union(a,b):
        ra,rb=find(a),find(b)
        if ra!=rb: parent[max(ra,rb)]=min(ra,rb)
    by_fp={}
    for i,it in enumerate(items):
        if it["_fp"]:
            if it["_fp"] in by_fp: union(i,by_fp[it["_fp"]])
            by_fp.setdefault(it["_fp"],i)
    clusters={}
    for i in range(len(items)): clusters.setdefault(find(i),[]).append(items[i])
    key_to_case={}
    for c in cases:
        for k in c.get("keys",[]): key_to_case.setdefault(k,c)
    added=0; smap={s["id"]:s for s in sources}
    for members in clusters.values():
        keys=sorted({("fp:"+m["_fp"]) for m in members if m["_fp"]}|
                    {("x:"+m["_sid"]) for m in members if m["_sid"]}|
                    {("t:"+hashlib.sha1(((m["title"] or "")+m["source"]).encode()).hexdigest()[:16]) for m in members if m["title"]})
        if any(k in removed for k in keys): continue
        existing=next((key_to_case[k] for k in keys if k in key_to_case),None)
        members.sort(key=lambda m:(not m["full"],-(len(m["prompt"] or "")),m["source"]))
        p=members[0]
        if existing is None:
            cid=hashlib.sha1(keys[0].encode()).hexdigest()[:10] if keys else hashlib.sha1((p["title"] or "").encode()).hexdigest()[:10]
            if cid in removed: continue
            existing={"id":cid,"added_at":TODAY,"keys":[]}; cases.append(existing); added+=1
        c=existing
        c["keys"]=sorted(set(c.get("keys",[]))|set(keys))
        for k in c["keys"]: key_to_case.setdefault(k,c)
        was_full=c.get("mode")=="full"
        if (p["full"] and not was_full) or not c.get("source"):
            c["mode"]="full" if p["full"] else "link-only"; c["prompt"]=p["prompt"] if p["full"] else None
            c["source"]={"id":p["source"],"repo":smap[p["source"]]["repo"],"url":p["source_url"],"license":p["license"]}
            c["author"]={"name":p["author"],"url":p["author_url"]}
        c["title"]=c.get("title") or firstv(*[m["title"] for m in members])
        c["title_zh"]=c.get("title_zh") or firstv(*[m["title_zh"] for m in members])
        if not c.get("original_url"): c["original_url"]=firstv(*[m["original_url"] for m in members])
        if not c.get("image"): c["image"]=firstv(*[m["image"] for m in members])
        if not c.get("video_url"): c["video_url"]=firstv(*[m["video_url"] for m in members])
        if not c.get("model"): c["model"]=firstv(*[m["model"] for m in members])
        if not c.get("duration"): c["duration"]=firstv(*[m["duration"] for m in members])
        if not c.get("ratio"): c["ratio"]=firstv(*[m["ratio"] for m in members])
        c.setdefault("category",categorize(p))
        also={(a["source"],a["url"]) for a in c.get("also_in",[])}
        for m in members:
            if m["source"]!=c["source"]["id"] and m["source_url"]: also.add((m["source"],m["source_url"]))
        c["also_in"]=[{"source":s,"url":u} for s,u in sorted(also)]
    cases=[c for c in cases if c["id"] not in removed and not any(k in removed for k in c.get("keys",[]))]
    for c in cases:
        c.setdefault("image",None); c.setdefault("category","其他案例"); c.setdefault("model",REPO_MODEL)
    cases.sort(key=lambda c:(c["added_at"],c["id"]))
    counts={}
    for c in cases:
        sid=c["source"]["id"]; counts.setdefault(sid,{"full":0,"link-only":0}); counts[sid][c["mode"]]+=1
    db={"name":REPO_NAME,"model":REPO_MODEL,"updated_at":TODAY if added or not db.get("updated_at") else db["updated_at"],
        "count":len(cases),"sources":[{k:v for k,v in s.items() if not k.startswith("_")} for s in sources],
        "source_counts":counts,"cases":cases}
    os.makedirs(os.path.dirname(DATA),exist_ok=True)
    json.dump(db,open(DATA,"w",encoding="utf-8"),ensure_ascii=False,indent=1); open(DATA,"a").write("\n")
    json.dump({"added":added,"total":len(cases),"sources":report},open(os.path.join(ROOT,"data","sync-report.json"),"w",encoding="utf-8"),ensure_ascii=False,indent=1)
    write_index(db); update_readme(db)
    open(os.path.join(ROOT,".sync-summary"),"w").write("sync: +%d new cases (total %d)"%(added,len(cases)))
    log("added %d, total %d"%(added,len(cases)))

def firstv(*vals):
    for v in vals:
        if v: return v
    return None

def write_index(db):
    lines=["# 自动同步案例库（%s）"%db["model"],"",
      "> 本页由 GitHub Actions 从多个公开上游每日自动合并生成，按提示词去重并保留作者与来源署名。",
      "> 共 **%d** 条案例，最后同步：**%s**。结构化数据见 `data/cases.json`。"%(db["count"],db["updated_at"]),
      "","## 案例目录",""]
    by_cat={}
    for c in db["cases"]: by_cat.setdefault(c["category"],[]).append(c)
    for cat in sorted(by_cat):
        lines.append("### %s（%d）"%(cat,len(by_cat[cat]))); lines.append("")
        for c in by_cat[cat]:
            title=c.get("title_zh") or c.get("title") or c["id"]
            url=c.get("original_url") or c["source"]["url"]
            au=(c.get("author") or {}).get("name")
            bits=["- [%s](%s)"%(title,url)]
            if au: bits.append(" — %s"%au)
            bits.append(" · 来源 `%s`"%c["source"]["id"])
            lines.append("".join(bits))
        lines.append("")
    lines+=["## 来源统计","","| 来源仓库 | 许可 | 完整 | 仅链接 |","|---|---|---:|---:|"]
    smap={s["id"]:s for s in db["sources"]}
    for sid,c in sorted(db["source_counts"].items(),key=lambda x:-(x[1]["full"]+x[1]["link-only"])):
        s=smap.get(sid,{})
        lines.append("| [%s](https://github.com/%s) | %s | %d | %d |"%(sid,s.get("repo",""),s.get("license",""),c["full"],c["link-only"]))
    lines.append("")
    open(INDEX,"w",encoding="utf-8").write("\n".join(lines))

def esc(s): return str(s).replace("\\","\\\\").replace("[","\\[").replace("]","\\]")
def cimg(c):
    for k in ("image","poster_url","thumbnail","img"):
        v=c.get(k)
        if isinstance(v,str) and v.startswith("http"): return v
    return None

def update_readme(db):
    cases=db.get("cases",[])
    pool=[c for c in cases if cimg(c) and c.get("prompt")]
    if len(pool)<12: pool=[c for c in cases if c.get("prompt")] or cases
    by_cat={}
    for c in pool: by_cat.setdefault(c.get("category") or "其他案例",[]).append(c)
    model=db.get("model") or db.get("name")
    PER_CAT,MAX_TOTAL=10,30
    preview=[]; shown=0
    for cat in sorted(by_cat,key=lambda k:-len(by_cat[k])):
        rows=by_cat[cat]; block=["### %s（%d）"%(cat,len(rows)),""]; took=0
        for c in rows:
            if took>=PER_CAT or shown>=MAX_TOTAL: break
            title=esc(c.get("title_zh") or c.get("title") or c.get("id"))
            url=c.get("original_url"); au=(c.get("author") or {}).get("name")
            head="**[%s](%s)**"%(title,url) if isinstance(url,str) and url.startswith("http") else "**%s**"%title
            if au: head+=" · @%s"%esc(str(au))
            block+= [head,""]
            img=cimg(c)
            if img: block+=['<img src="%s" width="240" alt="%s" />'%(img,title),""]
            prompt=(c.get("prompt") or "").strip()
            if prompt:
                block+=["<details open><summary>📝 提示词（点击折叠/展开）</summary>","","```text",prompt,"```","","</details>",""]
            block+=["---",""]; took+=1; shown+=1
        preview.extend(block)
        if shown>=MAX_TOTAL:
            preview.append("> 以上为图文速览（每类最多 %d 条，共 %d 条）。完整 **%d** 条见 [SYNCED_CASES.md](SYNCED_CASES.md)。"%(PER_CAT,shown,len(cases))); preview.append(""); break
    lines=[SEC_START,"## 自动同步案例库（%s）"%model,"",
      "> 由 GitHub Actions 每日从多个公开仓库合并、去重、署名后自动生成。图片为原帖/官方外链，提示词点开即可复制。","",
      "**当前合计 %d 条案例**（%s 更新）· 完整索引见 [SYNCED_CASES.md](SYNCED_CASES.md)，结构化数据见 `data/cases.json`。"%(db["count"],db["updated_at"]),"",
      "### 🖼️ 图文案例速览（打开即看）",""]+preview+[
      "同步逻辑见 `scripts/sync.py`，上游清单见 `sources.yml`，可在 Actions 页面手动触发。",SEC_END]
    section="\n".join(lines)
    md=open(README,encoding="utf-8").read() if os.path.exists(README) else "# Collection\n"
    if SEC_START in md and SEC_END in md:
        md=md.split(SEC_START)[0]+section+md.split(SEC_END)[1]
    else:
        md=md.rstrip("\n")+"\n\n---\n\n"+section+"\n"
    open(README,"w",encoding="utf-8").write(md)

if __name__=="__main__": main()
