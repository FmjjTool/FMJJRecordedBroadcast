"""服务器主体证明的封闭契约；不把票据、本地 uid 或昵称当作账号。

``user_info?u=`` 目前只证明已知登录状态，未取得其稳定主体语义的可信
契约，因而生产适配器表保持为空。新增适配器必须先核实服务端 self 来源、
主体命名空间和稳定性，再在代码中加入固定契约；配置或调用方不能注册。

证明只在一个固定管理器身份的 scope 内存中有效；不会序列化主体/票据。
"""
from __future__ import annotations

import hashlib
import hmac
from typing import NamedTuple

_ISSUER_SEAL = object()
SELF_SOURCE = ("https", "docs.qq.com", "/cgi-bin/online_docs/user_info")


class _SelfContract(NamedTuple):
    issuer: str
    source: tuple[str, str, str]
    subject_of: object


# 不从 uid/qq_nick/Cookie 推断。缺少可信适配器时账户持久化必须明确阻塞。
_VERIFIED_SELF_CONTRACTS: tuple[_SelfContract, ...] = ()


class _PrincipalProof:
    __slots__ = ("_seal", "_binding", "_partition")

    def __init__(self, seal, binding, issuer: str, subject: str):
        if seal is not _ISSUER_SEAL:
            raise ValueError("服务器账号身份不可核实")
        raw = ("tcdoc-principal-v1\0" + issuer + "\0" + subject).encode("utf-8")
        object.__setattr__(self, "_seal", seal)
        object.__setattr__(self, "_binding", binding)
        object.__setattr__(self, "_partition", "account-" + hashlib.sha256(raw).hexdigest())

    def __setattr__(self, name, value):
        raise AttributeError("服务器主体证明不可修改")

    def __repr__(self):
        return "_PrincipalProof(<protected>)"


def _proof_from_self_response(source, data, binding):
    """仅固定可信适配器可签发；HTTP 来源、结构与登录状态由调用边界先验。"""
    for contract in _VERIFIED_SELF_CONTRACTS:
        if contract.source != source:
            continue
        issuer = contract.issuer
        subject = contract.subject_of(data)
        if (type(issuer) is not str or not 1 <= len(issuer) <= 128
                or type(subject) is not str or not 1 <= len(subject) <= 1024
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in issuer + subject)):
            raise ValueError("服务器账号身份不可核实")
        return _PrincipalProof(_ISSUER_SEAL, binding, issuer, subject)
    return None


def _partition_for(proof, binding):
    if (type(proof) is not _PrincipalProof or proof._seal is not _ISSUER_SEAL
            or proof._binding is not binding):
        raise ValueError("服务器账号身份不可核实")
    return proof._partition


def _same_principal(first, second, binding):
    return hmac.compare_digest(_partition_for(first, binding),
                               _partition_for(second, binding))
