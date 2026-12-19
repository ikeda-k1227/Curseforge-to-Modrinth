#!/usr/bin/env python3
"""
CurseForge → Modrinth 変換ツール
CurseForgeのModパックzip(manifest.json形式)を、Modrinthでインポートできる .mrpack に変換します。

仕組み:
  1. manifest.json から projectID / fileID を読む
  2. CurseForge API でファイル名・SHA1・ダウンロードURLを取得 (APIキーが必要)
  3. SHA1 で Modrinth を検索し、見つかったMODは Modrinth の配布URLで登録
  4. Modrinthに無いMODは、CurseForgeからダウンロードして overrides に同梱
  5. 元zipの overrides フォルダ(設定ファイル等)もそのまま引き継ぐ

使い方:
  GUI : python cf2mr.py
  CLI : python cf2mr.py 入力.zip [出力.mrpack]   (APIキーは環境変数 CF_API_KEY)
"""
import hashlib
import json
import os
import sys
import threading
import urllib.request
import urllib.error
import zipfile

CF_API = "https://api.curseforge.com/v1"
MR_API = "https://api.modrinth.com/v2"
UA = "cf2mr-converter/1.0 (personal tool)"
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".cf2mr.json")

CLASS_DIR = {6: "mods", 12: "resourcepacks", 6552: "shaderpacks"}
LOADER_MAP = {
    "forge": "forge",
    "neoforge": "neoforge",
    "fabric": "fabric-loader",
    "quilt": "quilt-loader",
}


# ---------------------------------------------------------------- HTTP
def http_json(url, data=None, headers=None):
    h = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        h.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def http_bytes(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


# ---------------------------------------------------------------- 変換本体
def convert(src, dst, api_key, log=print, progress=lambda v, m: None):
    if not api_key:
        raise RuntimeError("CurseForge APIキーが必要です。")
    cf_headers = {"x-api-key": api_key}

    with zipfile.ZipFile(src) as zin:
        if "manifest.json" not in zin.namelist():
            raise RuntimeError("manifest.json が見つかりません。CurseForgeのModパックzipではないようです。")
        manifest = json.loads(zin.read("manifest.json").decode("utf-8-sig"))

        mc = manifest["minecraft"]
        mc_version = mc["version"]
        deps = {"minecraft": mc_version}
        loaders = mc.get("modLoaders", [])
        primary = next((l for l in loaders if l.get("primary")), loaders[0] if loaders else None)
        if primary:
            name, _, ver = primary["id"].partition("-")
            key = LOADER_MAP.get(name.lower())
            if key:
                deps[key] = ver
            else:
                log(f"[警告] 未対応のローダー: {primary['id']}")
        log(f"Minecraft {mc_version} / 依存: {deps}")

        entries = manifest.get("files", [])
        file_ids = [e["fileID"] for e in entries]
        required = {e["fileID"]: e.get("required", True) for e in entries}
        log(f"MOD数: {len(entries)}")

        # --- CurseForge: ファイル情報
        progress(5, "CurseForgeからファイル情報を取得中…")
        cf_files = {}
        for part in chunks(file_ids, 100):
            res = http_json(f"{CF_API}/mods/files", {"fileIds": part}, cf_headers)
            for f in res["data"]:
                cf_files[f["id"]] = f
        missing = [i for i in file_ids if i not in cf_files]
        for i in missing:
            log(f"[警告] CurseForgeにファイル情報がありません: fileID={i}")

        # --- CurseForge: 種別(mods / resourcepacks / shaderpacks)
        progress(15, "MODの種別を取得中…")
        mod_ids = sorted({f["modId"] for f in cf_files.values()})
        class_of = {}
        for part in chunks(mod_ids, 100):
            try:
                res = http_json(f"{CF_API}/mods", {"modIds": part}, cf_headers)
                for m in res["data"]:
                    class_of[m["id"]] = m.get("classId")
            except urllib.error.URLError as e:
                log(f"[警告] 種別の取得に失敗(すべてmods扱い): {e}")
                break

        def dest_dir(f):
            return CLASS_DIR.get(class_of.get(f["modId"]), "mods")

        def sha1_of(f):
            for h in f.get("hashes", []):
                if h.get("algo") == 1:
                    return h["value"].lower()
            return None

        # --- Modrinth: SHA1照合
        progress(25, "Modrinthと照合中…")
        sha_to_cf = {}
        for fid, f in cf_files.items():
            s = sha1_of(f)
            if s:
                sha_to_cf[s] = f
        mr_hit = {}
        for part in chunks(list(sha_to_cf.keys()), 200):
            res = http_json(f"{MR_API}/version_files", {"hashes": part, "algorithm": "sha1"})
            for h, ver in res.items():
                for vf in ver["files"]:
                    if vf["hashes"].get("sha1", "").lower() == h.lower():
                        mr_hit[h.lower()] = vf
                        break

        index_files = []
        override_blobs = []  # (arcname, bytes)
        not_found = []

        total = len(cf_files)
        for n, (fid, f) in enumerate(cf_files.items(), 1):
            progress(30 + 60 * n / max(total, 1), f"処理中 {n}/{total}: {f['fileName']}")
            s = sha1_of(f)
            env = {"client": "required", "server": "required"} if required.get(fid, True) \
                else {"client": "optional", "server": "optional"}
            if s and s in mr_hit:
                vf = mr_hit[s]
                index_files.append({
                    "path": f"{dest_dir(f)}/{vf['filename']}",
                    "hashes": {"sha1": vf["hashes"]["sha1"], "sha512": vf["hashes"]["sha512"]},
                    "env": env,
                    "downloads": [vf["url"]],
                    "fileSize": vf["size"],
                })
                continue

            # Modrinthに無い → CurseForgeから取得してoverridesに同梱
            url = f.get("downloadUrl")
            if not url:
                i = f["id"]
                url = f"https://edge.forgecdn.net/files/{i // 1000}/{i % 1000}/{f['fileName']}"
            try:
                data = http_bytes(url)
                override_blobs.append((f"overrides/{dest_dir(f)}/{f['fileName']}", data))
                log(f"[同梱] Modrinthに無いためoverridesへ: {f['fileName']}")
            except Exception as e:
                not_found.append(f)
                log(f"[失敗] 取得できません(手動導入が必要): {f['fileName']} "
                    f"https://www.curseforge.com/projects/{f['modId']} ({e})")

        # --- 書き出し
        progress(92, "mrpackを書き出し中…")
        index = {
            "formatVersion": 1,
            "game": "minecraft",
            "versionId": str(manifest.get("version", "1.0.0")),
            "name": manifest.get("name", "Converted Pack"),
            "summary": f"Converted from CurseForge pack by {manifest.get('author', 'unknown')}",
            "files": index_files,
            "dependencies": deps,
        }
        ov = manifest.get("overrides", "overrides").strip("/")
        with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
            zout.writestr("modrinth.index.json", json.dumps(index, indent=2, ensure_ascii=False))
            for arc, data in override_blobs:
                zout.writestr(arc, data)
            prefix = ov + "/"
            for info in zin.infolist():
                if info.is_dir() or not info.filename.startswith(prefix):
                    continue
                rel = info.filename[len(prefix):]
                zout.writestr("overrides/" + rel, zin.read(info))

    progress(100, "完了")
    log("")
    log(f"完了: Modrinth登録 {len(index_files)} 件 / overrides同梱 {len(override_blobs)} 件 / 失敗 {len(not_found)} 件")
    log(f"出力: {dst}")
    return len(index_files), len(override_blobs), len(not_found)


# ---------------------------------------------------------------- GUI
def run_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, scrolledtext

    root = tk.Tk()
    root.title("CurseForge → Modrinth 変換")
    root.geometry("640x500")

    cfg = {}
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fp:
            cfg = json.load(fp)
    except Exception:
        pass

    v_in = tk.StringVar()
    v_out = tk.StringVar()
    v_key = tk.StringVar(value=os.environ.get("CF_API_KEY", cfg.get("api_key", "")))
    v_save = tk.BooleanVar(value=bool(cfg.get("api_key")))

    frm = ttk.Frame(root, padding=10)
    frm.pack(fill="both", expand=True)
    frm.columnconfigure(1, weight=1)

    def pick_in():
        p = filedialog.askopenfilename(title="CurseForgeのzipを選択", filetypes=[("zip", "*.zip")])
        if p:
            v_in.set(p)
            v_out.set(os.path.splitext(p)[0] + ".mrpack")

    def pick_out():
        p = filedialog.asksaveasfilename(defaultextension=".mrpack", filetypes=[("Modrinth pack", "*.mrpack")])
        if p:
            v_out.set(p)

    ttk.Label(frm, text="入力zip").grid(row=0, column=0, sticky="w", pady=3)
    ttk.Entry(frm, textvariable=v_in).grid(row=0, column=1, sticky="ew", padx=5)
    ttk.Button(frm, text="参照", command=pick_in).grid(row=0, column=2)
    ttk.Label(frm, text="出力mrpack").grid(row=1, column=0, sticky="w", pady=3)
    ttk.Entry(frm, textvariable=v_out).grid(row=1, column=1, sticky="ew", padx=5)
    ttk.Button(frm, text="参照", command=pick_out).grid(row=1, column=2)
    ttk.Label(frm, text="CurseForge APIキー").grid(row=2, column=0, sticky="w", pady=3)
    ttk.Entry(frm, textvariable=v_key, show="*").grid(row=2, column=1, columnspan=2, sticky="ew", padx=5)
    ttk.Checkbutton(frm, text="APIキーをこのPCに保存する", variable=v_save).grid(row=3, column=1, sticky="w")

    btn = ttk.Button(frm, text="変換開始")
    btn.grid(row=4, column=0, columnspan=3, pady=8)
    bar = ttk.Progressbar(frm, maximum=100)
    bar.grid(row=5, column=0, columnspan=3, sticky="ew")
    status = ttk.Label(frm, text="")
    status.grid(row=6, column=0, columnspan=3, sticky="w")
    box = scrolledtext.ScrolledText(frm, height=14, state="disabled")
    box.grid(row=7, column=0, columnspan=3, sticky="nsew", pady=5)
    frm.rowconfigure(7, weight=1)

    def log(msg):
        def _f():
            box.configure(state="normal")
            box.insert("end", msg + "\n")
            box.see("end")
            box.configure(state="disabled")
        root.after(0, _f)

    def progress(v, m):
        root.after(0, lambda: (bar.configure(value=v), status.configure(text=m)))

    def work():
        try:
            convert(v_in.get(), v_out.get(), v_key.get().strip(), log, progress)
            root.after(0, lambda: messagebox.showinfo("完了", "変換が完了しました。ログを確認してください。"))
        except Exception as e:
            log(f"[エラー] {e}")
            root.after(0, lambda: messagebox.showerror("エラー", str(e)))
        finally:
            root.after(0, lambda: btn.configure(state="normal"))

    def start():
        if not v_in.get() or not v_out.get():
            messagebox.showwarning("入力不足", "入力zipと出力先を指定してください。")
            return
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as fp:
                json.dump({"api_key": v_key.get().strip()} if v_save.get() else {}, fp)
        except Exception:
            pass
        btn.configure(state="disabled")
        threading.Thread(target=work, daemon=True).start()

    btn.configure(command=start)
    root.mainloop()


if __name__ == "__main__":
    if len(sys.argv) >= 2:
        src = sys.argv[1]
        dst = sys.argv[2] if len(sys.argv) >= 3 else os.path.splitext(src)[0] + ".mrpack"
        convert(src, dst, os.environ.get("CF_API_KEY", ""),
                log=print, progress=lambda v, m: print(f"[{int(v):3d}%] {m}"))
    else:
        run_gui()
