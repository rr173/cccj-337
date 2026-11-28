"""密稿托管的密钥与加密原语。

模型
----
* 主密钥 KEK：32 字节随机数，存于**独立文件**（默认 ``$VAULT_DIR/master.key``），
  权限 600，与主工作区数据库、备份资料分开保管。备份资料里只有密文和被 KEK
  包装过的内容密钥，单独拿到备份文件无法还原原文。
* 内容密钥 DEK：每份密稿收存时独立生成 32 字节随机数，绝不复用——即使两份
  密稿文字完全相同，也是两把不同的 DEK、两团不同的密文，撤回其中一份不影响
  另一份。
* 正文用 AES-256-GCM 加密；DEK 再由 KEK 以 AES-256-GCM 包装。撤回即删除
  wrapped DEK 与密文（加密粉碎）：KEK 仍在也无物可解。

所有落库值均为版本前缀 + URL 安全 base64 的文本，便于 SQLite 存储与审计。
"""
from __future__ import annotations

import base64
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_KEY_BYTES = 32
_NONCE_BYTES = 12
_PREFIX = "v1"


class MasterKeyUnavailable(RuntimeError):
    """主密钥文件缺失或不可读；密稿无法加解密。"""


def _b64e(raw: bytes) -> str:
    return f"{_PREFIX}:{base64.urlsafe_b64encode(raw).decode('ascii')}"


def _b64d(token: str) -> bytes:
    prefix, _, payload = token.partition(":")
    if prefix != _PREFIX:
        raise ValueError(f"不支持的密文版本前缀: {prefix!r}")
    return base64.urlsafe_b64decode(payload.encode("ascii"))


def load_or_create_key(key_path: str) -> bytes:
    """读取 KEK；文件不存在时原子创建（0600 权限）。"""
    if os.path.exists(key_path):
        with open(key_path, "rb") as fh:
            key = fh.read()
        if len(key) != _KEY_BYTES:
            raise MasterKeyUnavailable(
                f"主密钥文件 {key_path} 长度非法（应为 {_KEY_BYTES} 字节）"
            )
        return key
    os.makedirs(os.path.dirname(os.path.abspath(key_path)), exist_ok=True)
    key = os.urandom(_KEY_BYTES)
    tmp = f"{key_path}.tmp.{os.getpid()}"
    # 先建文件再收紧权限，避免短暂的宽权限窗口
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(key)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        os.unlink(tmp)
        raise
    os.replace(tmp, key_path)
    os.chmod(key_path, 0o600)
    return key


class CryptoBox:
    """围绕一个 KEK 的加解密门面。"""

    def __init__(self, key: bytes):
        if len(key) != _KEY_BYTES:
            raise ValueError("KEK 必须为 32 字节")
        self._kek = AESGCM(key)

    # -- DEK 包装 -------------------------------------------------------- #

    def _wrap_dek(self, dek: bytes, doc_id: int) -> str:
        nonce = os.urandom(_NONCE_BYTES)
        wrapped = self._kek.encrypt(
            nonce, dek, f"dek-wrap/v1/{doc_id}".encode("utf-8")
        )
        return _b64e(nonce + wrapped)

    def _unwrap_dek(self, token: str, doc_id: int) -> bytes:
        blob = _b64d(token)
        nonce, wrapped = blob[:_NONCE_BYTES], blob[_NONCE_BYTES:]
        return self._kek.decrypt(
            nonce, wrapped, f"dek-wrap/v1/{doc_id}".encode("utf-8")
        )

    # -- 正文 ------------------------------------------------------------ #

    def encrypt_doc(self, plaintext: bytes, doc_id: int,
                    program_id: int, content_sha256: str) -> dict[str, str]:
        """生成新 DEK 并加密正文；返回可直接落库的三个文本字段。"""
        dek = os.urandom(_KEY_BYTES)
        nonce = os.urandom(_NONCE_BYTES)
        aad = (
            f"secret-doc/v1/program={program_id}/sha256={content_sha256}"
        ).encode("utf-8")
        ciphertext = AESGCM(dek).encrypt(nonce, plaintext, aad)
        return {
            "ciphertext": _b64e(ciphertext),
            "nonce": _b64e(nonce),
            "wrapped_dek": self._wrap_dek(dek, doc_id),
        }

    def decrypt_doc(self, *, doc_id: int, program_id: int,
                    content_sha256: str, ciphertext: str, nonce: str,
                    wrapped_dek: str) -> bytes:
        """还原正文；任一字段缺失（已撤回）或被篡改都会抛错。"""
        dek = self._unwrap_dek(wrapped_dek, doc_id)
        aad = (
            f"secret-doc/v1/program={program_id}/sha256={content_sha256}"
        ).encode("utf-8")
        return AESGCM(dek).decrypt(_b64d(nonce), _b64d(ciphertext), aad)
