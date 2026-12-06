"""Validated script, role and cue identities."""

from dataclasses import dataclass, field
import json
from pathlib import Path


@dataclass(frozen=True)
class Line:
    id: str
    role: str
    text: str
    variants: tuple[str, ...]
    after: tuple[str, ...]
    hint: str
    ending: str | None = None


@dataclass(frozen=True)
class Scene:
    id: str
    title: str
    lines: tuple[Line, ...]
    endings: tuple[dict, ...] = field(default=())

    def available(self, completed, ending=None):
        for line in self.lines:
            if line.id in completed:
                continue
            if line.ending is not None and ending != line.ending:
                continue
            locked = False
            for key in line.after:
                prerequisite = self.line(key)
                if prerequisite.ending is None:
                    if key not in completed:
                        locked = True
                        break
                    continue
                if prerequisite.ending != ending:
                    if ending is None:
                        locked = True  # 共用收场只等已选演法的前置
                        break
                    # 另一演法的专属前置与本句无关
                    continue
                if key not in completed:
                    locked = True
                    break
            if not locked:
                yield line

    def planning_available(self, completed):
        """Whole-graph availability for planning work that ignores ending forks."""
        return tuple(line for line in self.lines
                     if line.id not in completed and all(key in completed for key in line.after))

    def reachable(self, ending=None):
        completed = set()
        while allowed := tuple(self.available(completed, ending)):
            completed.update(line.id for line in allowed)
        return tuple(line for line in self.lines if line.id in completed)

    def line(self, key):
        for line in self.lines:
            if line.id == key:
                return line
        raise ValueError("这句台词不在当前场次。")


class Script:
    def __init__(self, path: Path):
        self.public = json.loads(path.read_text(encoding="utf-8"))
        self.roles = self.public["roles"]
        self.scenes = {}
        if not self.roles or not self.public["scenes"]:
            raise ValueError("剧本必须含角色和场次。")
        for scene in self.public["scenes"]:
            endings = self.read_endings(scene)
            lines = tuple(Line(row["id"], row["role"], row["text"], tuple(row["variants"]),
                               tuple(row["after"]), row["hint"], row.get("ending"))
                          for row in scene["lines"])
            if scene["id"] in self.scenes or not lines:
                raise ValueError("场次必须唯一且含有台词。")
            keys = {line.id for line in lines}
            if len(keys) != len(lines):
                raise ValueError("场次内有重复台词编号。")
            by_id = {line.id: line for line in lines}
            ending_ids = {ending["id"] for ending in endings}
            used_endings = {line.ending for line in lines if line.ending is not None}
            if endings and len(endings) != 2:
                raise ValueError("一个场次只能在共同开场后安排两种结尾。")
            if used_endings - ending_ids:
                raise ValueError("剧本引用了未声明的结尾编号。")
            if ending_ids - used_endings:
                raise ValueError("结尾编号必须声明且至少包含一句专属台词。")
            for line in lines:
                if line.role not in self.roles or set(line.after) - keys:
                    raise ValueError("剧本引用了未知角色或台词。")
                for key in line.after:
                    other = by_id[key]
                    if line.ending and other.ending and other.ending != line.ending:
                        raise ValueError("不同结尾的专属台词不能互相前置。")
            result = Scene(scene["id"], scene["title"], lines, endings)
            completed = set()
            while available := result.planning_available(completed):
                completed.update(line.id for line in available)
            if completed != keys:
                raise ValueError("剧本接话条件成环。")
            if endings:
                for ending in endings:
                    reached = set()
                    while available := tuple(result.available(reached, ending["id"])):
                        reached.update(line.id for line in available)
                    expected = {line.id for line in lines
                                if line.ending in (None, ending["id"])}
                    if reached != expected:
                        raise ValueError("结尾“" + ending["title"] + "”无法演到收场。")
            self.scenes[result.id] = result

    @staticmethod
    def read_endings(scene):
        raw = scene.get("endings", [])
        if not isinstance(raw, list):
            raise ValueError("结尾声明需为列表。")
        endings = []
        seen = set()
        for row in raw:
            if not isinstance(row, dict) or set(row) != {"id", "title"}:
                raise ValueError("每个结尾需含编号和名称。")
            identity, title = row["id"], row["title"]
            if not isinstance(identity, str) or not identity or len(identity) > 40 \
                    or not isinstance(title, str) or not title.strip() or len(title) > 40:
                raise ValueError("结尾编号和名称需为 1 到 40 个字。")
            if identity in seen:
                raise ValueError("结尾编号重复。")
            seen.add(identity)
            endings.append({"id": identity, "title": title.strip()})
        return tuple(endings)

    def scene(self, key):
        if key not in self.scenes:
            raise ValueError("请选择一个场次。")
        return self.scenes[key]
