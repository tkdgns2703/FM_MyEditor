from __future__ import annotations

import base64
import io
import os
import queue
import re
import sys
import threading
import tkinter as tk
import zipfile
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from xml.etree import ElementTree as ET

import fmsave
from openai import OpenAI
from PIL import Image, ImageOps, ImageTk

IMAGES = [("이미지", "*.png *.jpg *.jpeg *.webp"), ("모든 파일", "*.*")]
SAVES = [("Football Manager 세이브", "*.fm")]


def read_save(path):
    with fmsave.open(path) as save:
        managed = {row.club_uid for row in save.managed_clubs()}
        players = {player.uid: player for player in save.players()}
    return players, managed


def normalized_image(source, size=768, square=False):
    with Image.open(source) as raw:
        image = ImageOps.exif_transpose(raw).convert("RGBA")
        if square:
            return ImageOps.fit(image, (size, size), Image.Resampling.LANCZOS)
        image.thumbnail((size, size), Image.Resampling.LANCZOS)
        return image


def png(image):
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def generate(key, prompt, face, kit):
    client = OpenAI(api_key=key, timeout=180, max_retries=0)
    references = [
        (name, png(image), "image/png")
        for name, image in (("portrait.png", face), ("kit.png", kit))
        if image is not None
    ]
    options = dict(model="gpt-image-2", size="1024x1024", prompt=prompt)
    if references:
        response = client.images.edit(image=references, **options)
    else:
        response = client.images.generate(**options)
    return normalized_image(io.BytesIO(base64.b64decode(response.data[0].b64_json)))


def export_pack(path, entries):
    temp = path.with_suffix(".zip.tmp")
    root = ET.Element("record")
    ET.SubElement(root, "boolean", id="preload", value="false")
    maps = ET.SubElement(root, "list", id="maps")
    try:
        with zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as archive:
            for target, (_, image) in sorted(entries.items()):
                archive.writestr("FM27Faces/" + target + ".png", png(ImageOps.fit(
                    image, (512, 512), Image.Resampling.LANCZOS
                )))
                ET.SubElement(maps, "record", {
                    "from": target, "to": f"graphics/pictures/person/{target}/portrait"
                })
            archive.writestr("FM27Faces/config.xml", ET.tostring(
                root, encoding="utf-8", xml_declaration=True
            ))
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class Editor:
    def __init__(self, root):
        self.root = root
        root.title("FM27 페이스팩 에디터")
        root.geometry("1160x760")
        root.minsize(1000, 680)
        root.option_add("*Font", ("맑은 고딕", 10))
        self.players = {}
        self.prior = {}
        self.managed = set()
        self.selected = None
        self.drafts = {}
        self.pack = {}
        self.kits = {}
        self.jobs = queue.Queue()
        self.busy = False
        self.filter_timer = None
        self.search = tk.StringVar()
        self.mine = tk.BooleanVar(value=True)
        self.transfers = tk.BooleanVar()
        self.status = tk.StringVar(value="현재 FM27 세이브를 열어 주세요.")
        self.details = tk.StringVar(value="편집할 선수를 선택하세요.")
        self.target = tk.StringVar()
        self.regen = tk.BooleanVar()
        self.mode = tk.StringVar(value="실사 페이스 생성")
        self.key = tk.StringVar(value=os.getenv("OPENAI_API_KEY", ""))
        self.setup()
        self.root.after(100, self.poll)

    def setup(self):
        shell = ttk.Frame(self.root, padding=18)
        shell.pack(fill="both", expand=True)
        ttk.Label(shell, text="FM27 페이스팩 에디터", font=("맑은 고딕", 20, "bold")).pack(anchor="w")
        toolbar = ttk.Frame(shell)
        toolbar.pack(fill="x", pady=(12, 12))
        ttk.Button(toolbar, text="현재 세이브 열기", command=lambda: self.open_save(False)).pack(side="left")
        ttk.Button(toolbar, text="이전 세이브 열기", command=lambda: self.open_save(True)).pack(side="left", padx=6)
        ttk.Button(toolbar, text="페이스팩 ZIP 내보내기", command=self.export).pack(side="right")
        ttk.Label(shell, textvariable=self.status).pack(side="bottom", anchor="w", pady=(10, 0))
        panes = ttk.Panedwindow(shell, orient="horizontal")
        panes.pack(fill="both", expand=True)
        roster = ttk.Frame(panes, padding=(0, 0, 10, 0))
        editor = ttk.Frame(panes, padding=(10, 0, 0, 0))
        panes.add(roster, weight=2)
        panes.add(editor, weight=3)
        ttk.Label(roster, text="선수명 · 구단 · ID 검색").pack(anchor="w")
        ttk.Entry(roster, textvariable=self.search).pack(fill="x", pady=(3, 6))
        self.search.trace_add("write", self.schedule_filter)
        filters = ttk.Frame(roster)
        filters.pack(fill="x")
        ttk.Checkbutton(filters, text="내 구단만", variable=self.mine, command=self.refresh).pack(side="left")
        ttk.Checkbutton(filters, text="소속 변경만", variable=self.transfers, command=self.refresh).pack(side="left")
        listing = ttk.Frame(roster)
        listing.pack(fill="both", expand=True, pady=(6, 0))
        self.tree = ttk.Treeview(listing, columns=("name", "club", "age"), show="headings", selectmode="browse")
        for col, label, width in (("name", "선수", 155), ("club", "현재 구단", 125), ("age", "나이", 45)):
            self.tree.heading(col, text=label)
            self.tree.column(col, width=width, minwidth=38, stretch=col != "age")
        scroll = ttk.Scrollbar(listing, orient="vertical", command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.select)
        ttk.Label(editor, textvariable=self.details, wraplength=615, font=("맑은 고딕", 12, "bold")).pack(anchor="w")
        images = ttk.Frame(editor)
        images.pack(fill="x", pady=8)
        self.previews = {}
        for idx, (slot, label) in enumerate((("face", "원본 얼굴"), ("kit", "팀 유니폼"), ("result", "결과 이미지"))):
            card = ttk.LabelFrame(images, text=label, padding=5)
            card.grid(row=0, column=idx, sticky="nsew", padx=2)
            images.columnconfigure(idx, weight=1)
            canvas = tk.Canvas(card, width=144, height=144, bg="#172339", highlightthickness=0)
            canvas.pack(fill="x")
            self.previews[slot] = canvas
            ttk.Button(card, text="이미지 선택", command=lambda name=slot: self.open_image(name)).pack(fill="x", pady=(5, 0))
        ttk.Combobox(editor, state="readonly", textvariable=self.mode,
                     values=("실사 페이스 생성", "유니폼만 교체")).pack(fill="x", pady=(0, 5))
        ttk.Label(editor, text="외형 · 헤어스타일 · 표정 · 구도").pack(anchor="w")
        self.notes = tk.Text(editor, height=3, wrap="word")
        self.notes.pack(fill="x")
        ai = ttk.Frame(editor)
        ai.pack(fill="x", pady=8)
        ttk.Label(ai, text="OpenAI API 키").pack(side="left")
        ttk.Entry(ai, textvariable=self.key, show="•").pack(side="left", fill="x", expand=True, padx=5)
        ttk.Button(ai, text="API로 생성", command=self.run_image).pack(side="left")
        ttk.Button(ai, text="ChatGPT용 프롬프트 복사", command=self.copy_prompt).pack(side="left", padx=(5, 0))
        mapping = ttk.Frame(editor)
        mapping.pack(fill="x")
        ttk.Label(mapping, text="페이스팩 ID").pack(side="left")
        ttk.Entry(mapping, textvariable=self.target, width=15).pack(side="left", padx=5)
        ttk.Checkbutton(mapping, text="생성선수 (r-)", variable=self.regen).pack(side="left")
        ttk.Button(mapping, text="현재 결과 담기", command=self.add).pack(side="left", padx=5)
        ttk.Button(mapping, text="선택 선수 제외", command=self.remove).pack(side="left")
        self.count = ttk.Label(editor, text="내보낼 사진 0장")
        self.count.pack(anchor="w", pady=(8, 0))

    def start(self, label, work, done):
        if self.busy:
            return
        self.busy = True
        self.status.set(label)

        def worker():
            try:
                self.jobs.put((done, work(), None))
            except Exception as error:
                self.jobs.put((done, None, error))

        threading.Thread(target=worker, daemon=True).start()

    def poll(self):
        try:
            done, value, error = self.jobs.get_nowait()
        except queue.Empty:
            pass
        else:
            self.busy = False
            if error:
                self.status.set("작업 실패")
                messagebox.showerror("작업 실패", str(error), parent=self.root)
            else:
                done(value)
        self.root.after(100, self.poll)

    def open_save(self, previous):
        if self.busy:
            return
        path = filedialog.askopenfilename(filetypes=SAVES)
        if not path:
            return

        def loaded(value):
            players, managed = value
            if previous:
                self.prior = players
            else:
                if self.selected is not None:
                    self.remember()
                self.selected = None
                self.drafts.clear()
                self.pack.clear()
                self.kits.clear()
                self.count.configure(text="내보낼 사진 0장")
                self.players, self.managed = players, managed
                self.mine.set(bool(managed))
                self.show_player(None)
            self.refresh()

        if not previous and self.pack and not messagebox.askyesno(
            "세이브 열기", "현재 작업 목록을 비우고 다른 세이브를 열까요?"
        ):
            return
        self.start("세이브 읽는 중…", lambda: read_save(path), loaded)

    def prior_club(self, player):
        prior = self.prior.get(player.uid)
        if (prior is not None and prior.unique_id == player.unique_id
                and prior.name == player.name and prior.age is not None
                and player.age is not None and 0 <= player.age - prior.age <= 10
                and prior.club_uid is not None and player.club_uid is not None
                and prior.club_uid != player.club_uid):
            return prior.club_name
        return None

    def schedule_filter(self, *_):
        if self.filter_timer is not None:
            self.root.after_cancel(self.filter_timer)
        self.filter_timer = self.root.after(200, self.refresh)

    def refresh(self):
        self.filter_timer = None
        query = self.search.get().strip().casefold()
        total = 0
        self.tree.delete(*self.tree.get_children())
        for player in self.players.values():
            if self.mine.get() and player.club_uid not in self.managed:
                continue
            if self.transfers.get() and self.prior and not self.prior_club(player):
                continue
            if query not in f"{player.name} {player.club_name} {player.unique_id}".casefold():
                continue
            total += 1
            if total <= 1200:
                self.tree.insert("", "end", iid=str(player.uid),
                                 values=(player.name, player.club_name or "미확인", player.age))
        if self.selected is not None and self.tree.exists(str(self.selected)):
            self.tree.selection_set(str(self.selected))
        self.status.set(f"{total:,}명 검색됨" + (" · 처음 1,200명 표시" if total > 1200 else ""))

    def draft(self, uid):
        return self.drafts.setdefault(uid, {})

    def remember(self):
        if self.selected is not None:
            self.draft(self.selected).update(
                notes=self.notes.get("1.0", "end-1c"), target=self.target.get(),
                regen=self.regen.get(), mode=self.mode.get()
            )

    def select(self, _):
        selection = self.tree.selection()
        if selection and int(selection[0]) != self.selected:
            self.remember()
            self.show_player(int(selection[0]))

    def show_player(self, uid):
        self.selected = uid
        draft = self.draft(uid) if uid is not None else {}
        self.notes.delete("1.0", "end")
        self.notes.insert("1.0", draft.get("notes", ""))
        player = self.players.get(uid)
        default_id = "" if player is None or player.unique_id is None else str(player.unique_id)
        self.target.set(draft.get("target", default_id))
        self.regen.set(draft.get("regen", False))
        self.mode.set(draft.get("mode", "실사 페이스 생성"))
        if player is not None:
            club = player.club_name or "미확인"
            prior = self.prior_club(player)
            self.details.set(f"{player.name}  ·  {player.age}세  ·  {prior + ' → ' if prior else ''}{club}")
        else:
            self.details.set("편집할 선수를 선택하세요.")
        self.repaint()

    def kit_key(self, uid):
        club = self.players[uid].club_uid
        return ("club", club) if club is not None else ("player", uid)

    def repaint(self):
        draft = self.draft(self.selected) if self.selected is not None else {}
        kit = self.kits.get(self.kit_key(self.selected)) if self.selected is not None else None
        for slot, canvas in self.previews.items():
            canvas.delete("all")
            image = kit if slot == "kit" else draft.get(slot)
            if image is None:
                canvas.photo = None
                canvas.create_text(72, 72, text="이미지 없음", fill="#bfcee4")
            else:
                canvas.photo = ImageTk.PhotoImage(ImageOps.contain(image, (144, 144)))
                canvas.create_image(72, 72, image=canvas.photo)

    def require_selection(self):
        if self.selected is None:
            messagebox.showinfo("선수 선택", "먼저 편집할 선수를 선택하세요.")
            return False
        return True

    def open_image(self, slot):
        if not self.require_selection():
            return
        path = filedialog.askopenfilename(filetypes=IMAGES)
        if not path:
            return
        try:
            image = normalized_image(path)
        except (ValueError, OSError) as error:
            messagebox.showerror("이미지 읽기 실패", str(error))
            return
        if slot == "kit":
            self.kits[self.kit_key(self.selected)] = image
        else:
            self.draft(self.selected)[slot] = image
        self.repaint()

    def prompt(self):
        player = self.players[self.selected]
        if self.mode.get() == "유니폼만 교체":
            task = "Edit the portrait. Change only the clothing to match the kit reference. Preserve face, hair, pose, expression, lighting and background."
        else:
            task = "Create a photorealistic square football player portrait. Preserve the supplied game's face shape, skin tone, hair and facial hair. Use the kit reference when supplied."
        notes = self.notes.get("1.0", "end-1c").strip()
        return f"{task}\nAge: {player.age}. Club: {player.club_name or 'unspecified'}. Head and shoulders, full head visible, no text overlay.\n{notes}"

    def copy_prompt(self):
        if self.require_selection():
            self.root.clipboard_clear()
            self.root.clipboard_append(self.prompt())
            self.status.set("프롬프트 복사 완료 · ChatGPT에서 얼굴과 킷을 첨부한 후 결과를 가져오세요.")

    def run_image(self):
        if self.busy or not self.require_selection():
            return
        uid = self.selected
        key = self.key.get().strip()
        face = self.draft(uid).get("face")
        kit = self.kits.get(self.kit_key(uid))
        if not key:
            messagebox.showinfo("API 키", "OpenAI API 키를 입력하세요.")
            return
        if self.mode.get() == "유니폼만 교체" and (face is None or kit is None):
            messagebox.showinfo("이미지 선택", "원본 얼굴과 새 팀 유니폼 이미지를 선택하세요.")
            return
        prompt = self.prompt()

        def done(image):
            self.draft(uid)["result"] = image
            self.repaint()
            self.status.set(f"{self.players[uid].name} 이미지 생성 완료")

        self.start("OpenAI에서 이미지 생성 중…", lambda: generate(key, prompt, face, kit), done)

    def add(self):
        if not self.require_selection():
            return
        uid = self.selected
        image = self.draft(uid).get("result")
        raw = self.target.get().strip().removeprefix("r-")
        if image is None or not re.fullmatch(r"[0-9]{1,15}", raw):
            messagebox.showinfo("결과 및 ID", "결과 이미지와 숫자 형식의 선수 ID를 확인하세요.")
            return
        target = ("r-" if self.regen.get() else "") + raw
        if target in self.pack and self.pack[target][0] != uid:
            messagebox.showerror("중복 ID", "같은 페이스팩 ID가 다른 선수에게 지정되어 있습니다.")
            return
        self.remove()
        self.pack[target] = (uid, image)
        self.count.configure(text=f"내보낼 사진 {len(self.pack)}장")

    def remove(self):
        self.pack = {target: pair for target, pair in self.pack.items() if pair[0] != self.selected}
        self.count.configure(text=f"내보낼 사진 {len(self.pack)}장")

    def export(self):
        if self.busy or not self.pack:
            return
        path = filedialog.asksaveasfilename(initialfile="FM27Faces.zip", defaultextension=".zip",
                                            filetypes=[("ZIP 압축 파일", "*.zip")])
        if path:
            entries = self.pack.copy()
            self.start("페이스팩을 압축하는 중…", lambda: export_pack(Path(path), entries),
                       lambda _: self.status.set("저장 완료 · ZIP 내부 FM27Faces 폴더를 graphics/faces에 넣으세요."))


def self_test():
    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "output.zip"
        export_pack(path, {"r-123": (7, Image.new("RGBA", (32, 48), "red"))})
        with zipfile.ZipFile(path) as archive:
            assert archive.testzip() is None
            assert ET.fromstring(archive.read("FM27Faces/config.xml")).find(".//list/record").get(
                "to"
            ) == "graphics/pictures/person/r-123/portrait"
            with Image.open(io.BytesIO(archive.read("FM27Faces/r-123.png"))) as face:
                assert face.size == (512, 512)
    root = tk.Tk()
    root.withdraw()
    Editor(root)
    root.update_idletasks()
    root.destroy()


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    else:
        root = tk.Tk()
        Editor(root)
        root.mainloop()
