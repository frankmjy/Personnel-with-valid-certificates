"""
飞书多维表格读取模块
用于读取指定飞书多维表格的内容并打印指定列

使用方法:
    python feishu_reader.py                    # 打印所有列
    python feishu_reader.py --columns "姓名,身份证号"  # 打印指定列
"""

import json
import time
import argparse
import lark_oapi as lark
import os
import sys
import requests
from lark_oapi.api.bitable.v1 import *
from lark_oapi.api.drive.v1 import *
from lark_oapi.api.auth.v3 import *
from lark_oapi.api.wiki.v2 import *


# ==================== 配置 ====================
# Public repository safe defaults. Production credentials are loaded from the
# web UI user config file or from environment variables when this module is run
# directly.
APP_ID = os.getenv("FEISHU_APP_ID", "")
APP_SECRET = os.getenv("FEISHU_APP_SECRET", "")
APP_TOKEN = os.getenv("FEISHU_APP_TOKEN", "")
TABLE_ID = os.getenv("FEISHU_TABLE_ID", "")


class FeishuTableReader:
    """飞书多维表格读取器"""

    def __init__(
        self,
        app_id=APP_ID,
        app_secret=APP_SECRET,
        app_token=APP_TOKEN,
        table_id=TABLE_ID,
        logger=None,
    ):
        self.app_id = app_id
        self.app_secret = app_secret
        self.app_token = app_token
        self.table_id = table_id
        self.logger = logger
        self.tenant_token = None
        self.token_expire_time = 0
        self._client = None
        self._upload_parent_token = None
        self.last_error = ""

    def log(self, message: str):
        if self.logger:
            try:
                self.logger(message)
                return
            except Exception:
                pass
        print(message)
        try:
            sys.stdout.flush()
        except Exception:
            pass

    def _set_error(self, message: str):
        self.last_error = message
        self.log(message)

    @staticmethod
    def _mask_token(token: str) -> str:
        token = str(token or "")
        if len(token) <= 8:
            return token
        return f"{token[:4]}***{token[-4:]}"

    def _target_hint(self) -> str:
        return f"app_token={self._mask_token(self.app_token)}, table_id={self.table_id}"

    def _initialize_client(self):
        """初始化 Lark Client"""
        if not self._client:
            self._client = (
                lark.Client.builder()
                .app_id(self.app_id)
                .app_secret(self.app_secret)
                .enable_set_token(True)
                .log_level(lark.LogLevel.ERROR)
                .build()
            )
        return self._client

    def refresh_token(self):
        """获取/刷新 Tenant Access Token"""
        self.last_error = ""
        self.log("正在获取飞书 Token...")
        try:
            client = lark.Client.builder().build()

            req = (
                InternalTenantAccessTokenRequest.builder()
                .request_body(
                    InternalTenantAccessTokenRequestBody.builder()
                    .app_id(self.app_id)
                    .app_secret(self.app_secret)
                    .build()
                )
                .build()
            )

            resp = client.auth.v3.tenant_access_token.internal(req)

            if resp.success():
                data = json.loads(resp.raw.content)
                self.tenant_token = data["tenant_access_token"]
                expire_in = data.get("expire", 7200)
                self.token_expire_time = int(time.time()) + expire_in - 300
                self.log(f"Token 获取成功: {self.tenant_token[:15]}...")
                return True
            else:
                self._set_error(
                    f"Token 获取失败: {resp.code} - {resp.msg} "
                    f"(app_id={self.app_id}, app_token={self._mask_token(self.app_token)}, table_id={self.table_id})"
                )
                return False
        except Exception as e:
            self._set_error(
                f"Token 获取异常: {e} "
                f"(app_id={self.app_id}, app_token={self._mask_token(self.app_token)}, table_id={self.table_id})"
            )
            return False

    def ensure_token(self):
        """确保Token有效"""
        if not self.tenant_token or int(time.time()) >= self.token_expire_time:
            return self.refresh_token()
        return True

    def _try_convert_wiki_token(self):
        """尝试从 Wiki Token 转换为 Bitable Token"""
        self.log(
            f"检测到 WrongBaseToken (1254003)，尝试作为 Wiki 节点解析: {self.app_token}"
        )
        try:
            client = self._initialize_client()
            request = (
                GetNodeSpaceRequest.builder()
                .token(self.app_token)
                .obj_type("wiki")
                .build()
            )

            # 使用租户令牌
            option = (
                lark.RequestOption.builder()
                .tenant_access_token(self.tenant_token)
                .build()
            )
            response = client.wiki.v2.space.get_node(request, option)

            if response.success():
                # response.data.node.obj_token 是真实的 Bitable Token
                new_token = response.data.node.obj_token
                obj_type = response.data.node.obj_type
                if obj_type == "bitable":
                    self.log(f"Wiki 转换成功: {self.app_token} -> {new_token}")
                    self.app_token = new_token
                    self._upload_parent_token = new_token
                    return True
                else:
                    self.log(f"Wiki 节点类型不是 bitable: {obj_type}")
            else:
                self.log(f"Wiki 转换失败: {response.code} - {response.msg}")
        except Exception as e:
            self.log(f"Wiki 转换异常: {e}")
        return False

    def list_fields(self):
        """获取表格所有字段信息"""
        if not self.ensure_token():
            return None

        self.last_error = ""
        self.log("\n正在获取表格字段信息...")
        try:
            client = self._initialize_client()

            # 使用 retry 逻辑处理 Wiki Token
            max_retries = 1
            for attempt in range(max_retries + 1):
                request = (
                    ListAppTableFieldRequest.builder()
                    .app_token(self.app_token)
                    .table_id(self.table_id)
                    .build()
                )

                option = (
                    lark.RequestOption.builder()
                    .tenant_access_token(self.tenant_token)
                    .build()
                )
                response = client.bitable.v1.app_table_field.list(request, option)

                if response.success():
                    fields = response.data.items
                    self.log(f"共找到 {len(fields)} 个字段:")
                    field_names = []
                    for field in fields:
                        field_names.append(field.field_name)
                        self.log(f"  - {field.field_name} (类型: {field.type})")
                    return field_names
                elif response.code == 1254003 and attempt < max_retries:
                    if self._try_convert_wiki_token():
                        continue
                    else:
                        self._set_error(
                            f"获取字段失败 (Wiki转换失败): {response.code} - {response.msg} ({self._target_hint()})"
                        )
                        break
                else:
                    self._set_error(
                        f"获取字段失败: {response.code} - {response.msg} ({self._target_hint()})"
                    )
                    return None
        except Exception as e:
            self._set_error(f"获取字段异常: {e}")
            return None

    def _normalize_error_code(self, code):
        try:
            return int(code)
        except Exception:
            try:
                return int(str(code).strip())
            except Exception:
                return None

    def _is_parent_or_token_error(self, code) -> bool:
        code_int = self._normalize_error_code(code)
        return code_int in (1061044, 1254003)

    def _is_permission_error(self, code) -> bool:
        code_int = self._normalize_error_code(code)
        return code_int in (1061004, 403)

    def _build_upload_result(
        self,
        ok: bool,
        channel: str,
        parent_type: str,
        parent_node: str,
        file_token: str = None,
        code=None,
        msg: str = "",
    ) -> dict:
        return {
            "ok": ok,
            "channel": channel,
            "parent_type": parent_type,
            "parent_node": parent_node,
            "file_token": file_token,
            "code": code,
            "msg": msg,
        }

    def _ensure_bitable_token_for_upload(self, force_refresh: bool = False) -> str:
        """
        Normalize upload parent token:
        - If current token is a wiki node token, convert to bitable obj_token.
        - Cache the resolved token to avoid repeated conversion per image.
        """
        if self._upload_parent_token and not force_refresh:
            return self._upload_parent_token

        if not self.ensure_token():
            return self.app_token

        token = self.app_token
        try:
            client = self._initialize_client()
            request = (
                GetNodeSpaceRequest.builder()
                .token(token)
                .obj_type("wiki")
                .build()
            )
            option = (
                lark.RequestOption.builder()
                .tenant_access_token(self.tenant_token)
                .build()
            )
            response = client.wiki.v2.space.get_node(request, option)
            if response.success():
                obj_type = getattr(response.data.node, "obj_type", "")
                obj_token = getattr(response.data.node, "obj_token", "")
                if obj_type == "bitable" and obj_token:
                    if token != obj_token:
                        print(f"Upload parent token normalized: {token} -> {obj_token}")
                    self.app_token = obj_token
                    token = obj_token
        except Exception:
            # Most cases here mean the token is already a bitable token.
            pass

        self._upload_parent_token = token
        return token

    def _log_upload_failure(self, result: dict, file_name: str, file_size: int):
        parent_node = result.get("parent_node") or ""
        parent_hint = f"{parent_node[:8]}..." if parent_node else "None"
        print(
            f"Attachment upload failed[{result.get('channel')}]: code={result.get('code')} msg={result.get('msg')} "
            f"parent_type={result.get('parent_type')} parent_node={parent_hint} "
            f"file={file_name} size={file_size}"
        )
        if self._is_parent_or_token_error(result.get("code")):
            print("Hint: parent node/token mismatch, trying token refresh or fallback channel.")
        if self._is_permission_error(result.get("code")):
            print(
                "Hint: check Drive file permission and ensure app has edit access to the target bitable."
            )

    def _upload_via_bitable_image(self, file_path: str, parent_node: str) -> dict:
        file_name = os.path.basename(file_path)
        file_size = os.path.getsize(file_path)
        try:
            client = (
                lark.Client.builder()
                .enable_set_token(True)
                .log_level(lark.LogLevel.ERROR)
                .build()
            )
            with open(file_path, "rb") as f:
                request = (
                    UploadAllMediaRequest.builder()
                    .request_body(
                        UploadAllMediaRequestBody.builder()
                        .file_name(file_name)
                        .parent_type("bitable_image")
                        .parent_node(parent_node)
                        .size(str(file_size))
                        .file(f)
                        .build()
                    )
                    .build()
                )
                option = (
                    lark.RequestOption.builder()
                    .tenant_access_token(self.tenant_token)
                    .build()
                )
                response = client.drive.v1.media.upload_all(request, option)
                if response.success():
                    return self._build_upload_result(
                        ok=True,
                        channel="bitable_image",
                        parent_type="bitable_image",
                        parent_node=parent_node,
                        file_token=response.data.file_token,
                    )
                return self._build_upload_result(
                    ok=False,
                    channel="bitable_image",
                    parent_type="bitable_image",
                    parent_node=parent_node,
                    code=response.code,
                    msg=response.msg,
                )
        except Exception as e:
            return self._build_upload_result(
                ok=False,
                channel="bitable_image",
                parent_type="bitable_image",
                parent_node=parent_node,
                msg=str(e),
            )

    def _upload_via_ccm_import_open(self, file_path: str, parent_node: str) -> dict:
        file_name = os.path.basename(file_path)
        file_size = os.path.getsize(file_path)
        file_ext = os.path.splitext(file_name)[1].lstrip(".").lower() or "png"
        url = "https://open.feishu.cn/open-apis/drive/v1/medias/upload_all"

        try:
            with open(file_path, "rb") as f:
                file_bytes = f.read()

            # Keep checksum consistent with official examples.
            def adler32(data: bytes) -> int:
                a = 1
                b = 0
                for byte in data:
                    a = (a + byte) % 65521
                    b = (b + a) % 65521
                return (b << 16) | a

            files = {
                "file": (file_name, file_bytes, "application/octet-stream"),
            }
            data = {
                "file_name": file_name,
                "parent_type": "ccm_import_open",
                "parent_node": parent_node,
                "size": str(file_size),
                "checksum": str(adler32(file_bytes)),
                "extra": json.dumps(
                    {"obj_type": "bitable", "file_extension": file_ext},
                    ensure_ascii=False,
                ),
            }
            headers = {"Authorization": f"Bearer {self.tenant_token}"}
            response = requests.post(
                url, data=data, files=files, headers=headers, timeout=30
            )

            try:
                payload = response.json()
            except Exception:
                payload = {"code": response.status_code, "msg": response.text}

            if response.status_code == 200 and payload.get("code", -1) == 0:
                file_token = (payload.get("data") or {}).get("file_token")
                if file_token:
                    return self._build_upload_result(
                        ok=True,
                        channel="ccm_import_open",
                        parent_type="ccm_import_open",
                        parent_node=parent_node,
                        file_token=file_token,
                    )

            return self._build_upload_result(
                ok=False,
                channel="ccm_import_open",
                parent_type="ccm_import_open",
                parent_node=parent_node,
                code=payload.get("code", response.status_code),
                msg=payload.get("msg", response.text),
            )
        except Exception as e:
            return self._build_upload_result(
                ok=False,
                channel="ccm_import_open",
                parent_type="ccm_import_open",
                parent_node=parent_node,
                msg=str(e),
            )

    def upload_attachment(self, file_path: str) -> str:
        """
        Upload attachment for bitable with fallback:
        1) bitable_image
        2) fallback to ccm_import_open
        """
        if not self.ensure_token() or not os.path.exists(file_path):
            return None

        file_name = os.path.basename(file_path)
        file_size = os.path.getsize(file_path)
        print("--- Feishu attachment upload (bitable_image -> ccm_import_open) ---")
        print(f"Uploading attachment: {file_name} ({file_size} bytes)...")

        parent_node = self._ensure_bitable_token_for_upload()
        primary = self._upload_via_bitable_image(file_path, parent_node)
        if primary.get("ok"):
            print(f"Attachment upload success: {primary.get('file_token')}")
            return primary.get("file_token")
        self._log_upload_failure(primary, file_name, file_size)

        if self._is_parent_or_token_error(primary.get("code")):
            print("Hint: retry bitable_image after token refresh...")
            parent_node = self._ensure_bitable_token_for_upload(force_refresh=True)
            retry_primary = self._upload_via_bitable_image(file_path, parent_node)
            if retry_primary.get("ok"):
                print(f"Attachment upload success: {retry_primary.get('file_token')}")
                return retry_primary.get("file_token")
            self._log_upload_failure(retry_primary, file_name, file_size)

        print("Hint: switching upload channel to ccm_import_open...")
        fallback = self._upload_via_ccm_import_open(file_path, parent_node)
        if fallback.get("ok"):
            print(f"Attachment upload success: {fallback.get('file_token')}")
            return fallback.get("file_token")
        self._log_upload_failure(fallback, file_name, file_size)

        if self._is_parent_or_token_error(fallback.get("code")):
            print("Hint: retry ccm_import_open after token refresh...")
            parent_node = self._ensure_bitable_token_for_upload(force_refresh=True)
            retry_fallback = self._upload_via_ccm_import_open(file_path, parent_node)
            if retry_fallback.get("ok"):
                print(f"Attachment upload success: {retry_fallback.get('file_token')}")
                return retry_fallback.get("file_token")
            self._log_upload_failure(retry_fallback, file_name, file_size)

        print("Attachment upload finally failed, this file will be skipped.")
        return None

    def read_records(self, page_size=100):
        """读取表格所有记录"""
        if not self.ensure_token():
            return None

        self.last_error = ""
        self.log("\n正在读取表格记录...")
        try:
            client = self._initialize_client()

            all_records = []
            page_token = None

            while True:
                request_builder = (
                    ListAppTableRecordRequest.builder()
                    .app_token(self.app_token)
                    .table_id(self.table_id)
                    .page_size(page_size)
                )

                if page_token:
                    request_builder.page_token(page_token)

                request = request_builder.build()
                option = (
                    lark.RequestOption.builder()
                    .tenant_access_token(self.tenant_token)
                    .build()
                )
                response = client.bitable.v1.app_table_record.list(request, option)

                if response.success():
                    if response.data.items:
                        all_records.extend(response.data.items)

                    if response.data.has_more:
                        page_token = response.data.page_token
                    else:
                        break
                elif response.code == 1254003 and not all_records:
                    # 只有在第一页就失败且是 WrongBaseToken 时尝试转换
                    if self._try_convert_wiki_token():
                        continue
                    else:
                        self._set_error(
                            f"读取记录失败 (Wiki转换失败): {response.code} - {response.msg} ({self._target_hint()})"
                        )
                        return None
                else:
                    self._set_error(
                        f"读取记录失败: {response.code} - {response.msg} ({self._target_hint()})"
                    )
                    return None

            self.log(f"共读取 {len(all_records)} 条记录")
            return all_records
        except Exception as e:
            self._set_error(f"读取记录异常: {e}")
            return None

    def update_record(self, record_id: str, fields: dict) -> bool:
        """
        更新单条记录

        Args:
            record_id: 记录ID
            fields: 要更新的字段字典，如 {"高压证-到期日期": "2026-12-17"}

        Returns:
            bool: 更新是否成功
        """
        if not self.ensure_token():
            return False

        try:
            client = (
                lark.Client.builder()
                .enable_set_token(True)
                .log_level(lark.LogLevel.ERROR)
                .build()
            )

            request = (
                UpdateAppTableRecordRequest.builder()
                .app_token(self.app_token)
                .table_id(self.table_id)
                .record_id(record_id)
                .request_body(AppTableRecord.builder().fields(fields).build())
                .build()
            )

            option = (
                lark.RequestOption.builder()
                .tenant_access_token(self.tenant_token)
                .build()
            )
            response = client.bitable.v1.app_table_record.update(request, option)

            if response.success():
                return True
            else:
                print(f"更新记录失败: {response.code} - {response.msg}")
                return False
        except Exception as e:
            print(f"更新记录异常: {e}")
            return False

    def batch_update_records(self, updates: list) -> dict:
        """
        批量更新记录

        Args:
            updates: [{"record_id": "xxx", "fields": {...}}, ...]

        Returns:
            dict: {"success": count, "failed": count}
        """
        success_count = 0
        failed_count = 0

        for update in updates:
            record_id = update.get("record_id")
            fields = update.get("fields", {})

            if record_id and fields:
                if self.update_record(record_id, fields):
                    success_count += 1
                else:
                    failed_count += 1
            else:
                failed_count += 1

        print(f"批量更新完成: 成功 {success_count}, 失败 {failed_count}")
        return {"success": success_count, "failed": failed_count}

    def print_columns(self, columns=None):
        """打印指定列的数据"""
        # 获取字段信息
        all_fields = self.list_fields()
        if not all_fields:
            return

        # 读取记录
        records = self.read_records()
        if not records:
            return

        # 确定要打印的列
        if columns:
            target_columns = [c.strip() for c in columns.split(",")]
            # 验证列名
            invalid_cols = [c for c in target_columns if c not in all_fields]
            if invalid_cols:
                print(f"\n⚠ 警告: 以下列不存在: {invalid_cols}")
                target_columns = [c for c in target_columns if c in all_fields]
        else:
            target_columns = all_fields

        if not target_columns:
            print("没有有效的列可打印")
            return

        # 打印表头
        print("\n" + "=" * 80)
        print(f"表格内容（共 {len(records)} 条记录，显示列: {target_columns}）")
        print("=" * 80)

        # 打印每条记录
        for idx, record in enumerate(records, 1):
            print(f"\n--- 记录 {idx} ---")
            fields = record.fields
            for col in target_columns:
                value = fields.get(col, "")
                # 处理不同类型的值
                if isinstance(value, list):
                    # 可能是多选、人员等类型
                    if value and isinstance(value[0], dict):
                        value = ", ".join(
                            [str(v.get("text", v.get("name", str(v)))) for v in value]
                        )
                    else:
                        value = ", ".join([str(v) for v in value])
                elif isinstance(value, dict):
                    # 可能是链接、日期等类型
                    value = value.get("text", value.get("link", str(value)))
                print(f"  {col}: {value}")

        print("\n" + "=" * 80)
        return records


def main():
    parser = argparse.ArgumentParser(description="飞书多维表格读取工具")
    parser.add_argument(
        "--columns",
        "-c",
        type=str,
        help='要打印的列名，用逗号分隔，如: "姓名,身份证号"',
    )
    parser.add_argument(
        "--app-token", type=str, default=APP_TOKEN, help="多维表格 App Token"
    )
    parser.add_argument("--table-id", type=str, default=TABLE_ID, help="表格 ID")

    args = parser.parse_args()

    reader = FeishuTableReader(app_token=args.app_token, table_id=args.table_id)

    reader.print_columns(args.columns)


if __name__ == "__main__":
    main()
