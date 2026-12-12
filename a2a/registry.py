"""纯指针表. 写操作只修改候选副本, 完成原子替换后由 daemon 发布."""

from copy import copy
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .identity import Endpoint, check_handle


def atomic_json(path: Path, data: dict):
    # 临时文件与目标同目录, 默认 0600. replace 是提交点.
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False, mode="w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
        f.close()
        os.replace(f.name, path)


def _unique_object(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("state.json 含有重复键")
    return obj


def require_caller(caller):
    if not caller:
        raise ValueError("此操作需要调用方身份, 请用 --as 指定端点")
    return caller


class Registry:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.names: dict[str, str] = {}
        self.groups: dict[str, tuple[str, ...]] = {}
        self.twins: dict[str, str] = {}
        if self.path.exists():
            data = json.loads(self.path.read_bytes(), object_pairs_hook=_unique_object)
            self._load(data)

    def _load(self, data):
        if (not isinstance(data, dict) or set(data) != {"version", "names", "groups", "twins"}
                or type(data["version"]) is not int or data["version"] != 1
                or not isinstance(data["names"], dict) or not isinstance(data["groups"], dict)
                or not isinstance(data["twins"], list)):
            raise ValueError("state.json 格式或版本错误")
        for name, endpoint in data["names"].items():
            Endpoint.parse(endpoint)
            if endpoint in self.names.values():
                raise ValueError(f"{endpoint} 绑定了多个名字")
            self.names[check_handle(name)] = endpoint

        # 启动时拒绝损坏的关系, 不对磁盘数据做自动去重或抢占.
        for group, members in data["groups"].items():
            self.set_group(group, members)
            if len(self.groups[group]) != len(members):
                raise ValueError(f"组 {group} 有重复成员")
        for pair in data["twins"]:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError(f"twin 关系格式错误: {pair}")
            a, b = pair
            if not isinstance(a, str) or not isinstance(b, str):
                raise ValueError(f"twin 端点格式错误: {pair}")
            if a in self.twins or b in self.twins:
                raise ValueError(f"twin 关系重复: {pair}")
            self.bind(a, b)

    def draft(self):
        # 表内值都是不可变字符串或 tuple, 已发布的读快照不受后续写入影响.
        other = copy(self)
        other.names = self.names.copy()
        other.groups = self.groups.copy()
        other.twins = self.twins.copy()
        return other

    def dump(self):
        return {"version": 1, "names": self.names, "groups": self.groups,
                "twins": [[a, b] for a, b in self.twins.items() if a < b]}

    def save(self):
        atomic_json(self.path, self.dump())

    def endpoints(self):
        return list(dict.fromkeys([*self.names.values(), *self.twins]))

    def name_of(self, endpoint):
        return next((n for n, e in self.names.items() if e == endpoint), None)

    def check_name(self, name, endpoint=None, force=False):
        owner = self.names.get(check_handle(name))
        if owner and owner != endpoint and not force:
            raise ValueError(f"名字 {name} 已被 {owner} 占用")
        return owner

    def set_name(self, name, endpoint, force=False):
        Endpoint.parse(endpoint)
        owner = self.check_name(name, endpoint, force)
        old = self.name_of(endpoint)
        if old and old != name:
            del self.names[old]
            # 改名时保留原位置, 抢占同组成员时按首次出现去重.
            for group, members in self.groups.items():
                if old in members:
                    self.groups[group] = tuple(dict.fromkeys(name if m == old else m for m in members))
        self.names[name] = endpoint
        return {"endpoint": endpoint, "name": name, "previous": old,
                "displaced": owner if owner != endpoint else None}

    def remove_name(self, endpoint):
        name = self.name_of(endpoint)
        if not name:
            raise ValueError(f"{endpoint} 没有名字")
        del self.names[name]
        for group, members in list(self.groups.items()):
            if name in members:
                remaining = tuple(m for m in members if m != name)
                if remaining:
                    self.groups[group] = remaining
                else:
                    del self.groups[group]
        return {"endpoint": endpoint, "name": name}

    def set_group(self, group, members):
        check_handle(group)
        if not isinstance(members, list) or not members:
            raise ValueError("组成员必须是非空名字列表")
        for name in members:
            if check_handle(name) not in self.names:
                raise ValueError(f"组成员不存在: {name}")
        self.groups[group] = tuple(dict.fromkeys(members))
        return {"group": group, "members": self.groups[group]}

    def remove_group(self, group):
        if check_handle(group) not in self.groups:
            raise ValueError(f"组不存在: {group}")
        return {"group": group, "members": self.groups.pop(group)}

    def unbind(self, endpoint):
        if endpoint not in self.twins:
            raise ValueError(f"{endpoint} 没有 twin")
        other = self.twins.pop(endpoint)
        del self.twins[other]
        return {"endpoint": endpoint, "twin": other}

    def bind(self, a, b, replace=False):
        Endpoint.parse(a)
        Endpoint.parse(b)
        if a == b:
            raise ValueError("不能与自身绑定 twin")
        removed = []
        if self.twins.get(a) != b:
            for endpoint in (a, b):
                if endpoint in self.twins:
                    if not replace:
                        raise ValueError(f"{endpoint} 已有 twin, 请先解绑或使用 --replace")
                    removed.append(self.unbind(endpoint))
            self.twins[a], self.twins[b] = b, a
        return {"endpoint": a, "twin": b, "removed": removed}

    def forget(self, endpoint):
        # 只清理失效的一端, 另一端的名字及群籍独立存在.
        name = self.remove_name(endpoint)["name"] if endpoint in self.names.values() else None
        other = self.unbind(endpoint)["twin"] if endpoint in self.twins else None
        return {"endpoint": endpoint, "name": name, "twin": other}

    def resolve(self, selector, caller=None):
        if not isinstance(selector, str):
            raise ValueError("选择器必须是字符串")
        if ":" in selector:
            return [str(Endpoint.parse(selector))]
        if selector == "self":
            return [require_caller(caller)]
        if selector == "twin":
            if require_caller(caller) not in self.twins:
                raise ValueError(f"{caller} 没有 twin")
            return [self.twins[caller]]
        if selector.startswith("@"):
            group = check_handle(selector[1:])
            if group not in self.groups:
                raise ValueError(f"组不存在: {group}")
            return [self.names[n] for n in self.groups[group]]
        if check_handle(selector) not in self.names:
            raise ValueError(f"名字不存在: {selector}")
        return [self.names[selector]]

    def one(self, selector, caller):
        if isinstance(selector, str) and selector.startswith("@"):
            raise ValueError("单端点操作不能使用 @group")
        return self.resolve(selector, caller)[0]

    def expand(self, selectors, caller):
        if not isinstance(selectors, list):
            raise ValueError("需要选择器列表")
        return list(dict.fromkeys(e for s in selectors for e in self.resolve(s, caller)))
