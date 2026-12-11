import requests
import json
from typing import List, Dict, Any


class PanSou:
    """PanSou 资源搜索客户端"""
    
    def __init__(self, server: str):
        self.server = server.rstrip("/") if server else ""
        self.session = requests.Session()
        # 使用标准请求头
        self.session.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "QASX-PanSouClient/1.0"
        })

    def _request_json(self, url: str, params: dict):
        """发送 GET 请求并解析 JSON 响应"""
        try:
            resp = self.session.get(url, params=params, timeout=15)
            return resp.json()
        except Exception as e:
            return {"success": False, "message": str(e)}
    
    def _resolve_qoark_redirect(self, url: str) -> str:
        """
        解析 pan.qoark.cn 链接的重定向地址
        如果链接是 pan.qoark.cn，则获取重定向后的真实地址
        如果不是，则直接返回原链接
        """
        if not isinstance(url, str) or "pan.qoark.cn" not in url:
            return url
        
        try:
            # 创建新的 session 用于重定向解析（避免影响主 session）
            redirect_session = requests.Session()
            redirect_session.max_redirects = 10
            # 只获取头信息，不获取完整内容（HEAD 请求更快）
            resp = redirect_session.head(url, allow_redirects=True, timeout=10)
            
            # 如果成功重定向到 pan.quark.cn，返回重定向后的地址
            if resp.status_code == 200 and "pan.quark.cn" in resp.url:
                return resp.url
            # 如果 HEAD 请求失败，尝试 GET 请求（某些服务器可能不支持 HEAD）
            elif resp.status_code != 200:
                resp = redirect_session.get(url, allow_redirects=True, timeout=10)
                if resp.status_code == 200 and "pan.quark.cn" in resp.url:
                    return resp.url
            
            # 如果重定向失败或没有重定向到 pan.quark.cn，返回原链接
            return url
        except Exception as e:
            # 如果解析失败，返回原链接（避免影响其他功能）
            # 可以在这里添加日志记录错误
            return url

    def _get_pansou_source(self, result_item: dict, merged_item: dict = None) -> str:
        """
        获取PanSou内部来源信息
        返回格式：
        - "tg:频道名称" - 来自Telegram频道，需要+8小时
        - "plugin:插件名" - 来自指定插件，不+8小时  
        - "unknown" - 未知来源，不+8小时
        """
        # 优先从 results 的 channel 字段判断
        if result_item and result_item.get("channel"):
            channel = result_item.get("channel", "").strip()
            if channel:
                return f"tg:{channel}"
        
        # 从 merged_by_type 的 source 字段获取
        if merged_item and merged_item.get("source"):
            source = merged_item.get("source", "").strip()
            if source:
                return source
        
        # 默认返回 unknown
        return "unknown"

    def search(self, keyword: str, provider: str = "quark"):
        """
        搜索资源，按 provider 返回夸克或 115 分享链接。
        返回：{"success": True, "data": [{taskname, content, shareurl, tags[], pansou_source}]}
        """
        if not self.server:
            return {"success": False, "message": "PanSou未配置服务器"}

        provider = "115" if str(provider or "").strip() == "115" else "quark"
        # 与 PanSou 网页一致：res=merge 返回经排序/去重/过滤后的 merged_by_type，避免 TG 原始 results 的单字匹配噪声
        params = {
            "kw": keyword,
            "cloud_types": "115" if provider == "115" else "quark",
            "res": "merge"
        }
        
        # 优先使用 /api/search 路径
        url = f"{self.server}/api/search"
        result = self._request_json(url, params)
        
        if not result:
            return {"success": False, "message": "PanSou请求失败"}
        
        # 解析响应：兼容 {code, message, data: {results, merged_by_type}} 格式
        payload = result
        if isinstance(result.get("data"), dict):
            payload = result["data"]
        
        # 检查错误码
        if "code" in result and result.get("code") != 0:
            return {"success": False, "message": result.get("message") or "PanSou搜索失败"}
        
        # 解析结果：优先 merged_by_type（与 PanSou 网页一致），results 仅作兜底
        cleaned = []
        # 工具：移除标题中的链接
        def strip_links(text: str) -> str:
            if not isinstance(text, str):
                return text
            s = text
            import re
            s = re.sub(r"https?://\S+", "", s)
            s = re.sub(r"\b(?:pan\.quark\.cn|115\.com|115cdn\.com|anxia\.com)/\S+", "", s)
            s = re.sub(r"\s+", " ", s).strip(" -|·,，：:；;" + " ")
            return s.strip()
        
        try:
            # 1) merged_by_type: 主要数据源，使用 note 字段作为标题
            merged = payload.get("merged_by_type")
            if isinstance(merged, dict):
                for cloud_type, links in merged.items():
                    if isinstance(links, list):
                        for link in links:
                            if isinstance(link, dict):
                                url = link.get("url", "")
                                note = link.get("note", "")  # 使用 note 字段作为标题
                                note = strip_links(note)
                                datetime_str = link.get("datetime", "")  # 获取发布日期

                                # 获取PanSou内部来源
                                pansou_source = self._get_pansou_source(None, link)

                                if url:
                                    # 解析 pan.qoark.cn 链接的重定向地址
                                    url = self._resolve_qoark_redirect(url)
                                    cleaned.append({
                                        "taskname": note,
                                        "content": note,  # 如果没有 content，使用 note
                                        "shareurl": url,
                                        "tags": [cloud_type] if cloud_type else [],
                                        "publish_date": datetime_str,  # 原始时间
                                        "source": "PanSou",  # 添加来源标识
                                        "pansou_source": pansou_source  # 添加PanSou内部来源
                                    })

            # 2) results: 兜底，仅在 merged_by_type 为空时使用
            if not cleaned:
                results = payload.get("results", [])
                if isinstance(results, list):
                    for result_item in results:
                        if not isinstance(result_item, dict):
                            continue

                        # 从 result_item 获取标题、内容和发布日期
                        title = result_item.get("title", "")
                        title = strip_links(title)
                        content = result_item.get("content", "")
                        datetime_str = result_item.get("datetime", "")  # 获取发布日期

                        # 获取PanSou内部来源
                        pansou_source = self._get_pansou_source(result_item)

                        # 从 links 获取具体链接
                        links = result_item.get("links", [])
                        if isinstance(links, list):
                            for link in links:
                                if isinstance(link, dict):
                                    url = link.get("url", "")
                                    link_type = link.get("type", "")
                                    if url:  # 确保有有效链接
                                        # 解析 pan.qoark.cn 链接的重定向地址
                                        url = self._resolve_qoark_redirect(url)
                                        cleaned.append({
                                            "taskname": title,
                                            "content": content,
                                            "shareurl": url,
                                            "tags": [link_type] if link_type else (result_item.get("tags", []) or []),
                                            "publish_date": datetime_str,  # 原始时间（可能是 ISO）
                                            "source": "PanSou",  # 添加来源标识
                                            "pansou_source": pansou_source  # 添加PanSou内部来源
                                        })

            # 3) 直接 data 数组兜底
            if not cleaned and isinstance(payload, list):
                for item in payload:
                    if isinstance(item, dict):
                        url = item.get("url", "")
                        # 解析 pan.qoark.cn 链接的重定向地址
                        if url:
                            url = self._resolve_qoark_redirect(url)
                        cleaned.append({
                            "taskname": item.get("title", ""),
                            "content": item.get("content", ""),
                            "shareurl": url,
                            "tags": item.get("tags", []) or [],
                            "publish_date": item.get("datetime", ""),  # 原始时间
                            "source": "PanSou",  # 添加来源标识
                            "pansou_source": "unknown"  # 兜底来源
                        })
                        
        except Exception as e:
            return {"success": False, "message": f"解析PanSou结果失败: {str(e)}"}
        
        # 二次过滤：只保留当前任务网盘的链接
        def matches_provider(url: str, tags) -> bool:
            text = str(url or "").lower()
            tag_text = " ".join(str(tag or "").lower() for tag in (tags or []))
            is_115 = any(host in text for host in ("115.com", "115cdn.com", "anxia.com")) or "115" in tag_text.split()
            if provider == "115":
                return is_115
            return (not is_115) and (("quark" in tag_text) or ("pan.quark.cn" in text) or ("pan.qoark.cn" in text))

        if cleaned:
            filtered = []
            for item in cleaned:
                try:
                    if matches_provider(item.get("shareurl", ""), item.get("tags", []) or []):
                        filtered.append(item)
                except Exception:
                    continue
            cleaned = filtered
        
        if not cleaned:
            label = "115" if provider == "115" else "夸克"
            return {"success": False, "message": f"PanSou搜索无{label}网盘结果"}
        
        # 去重：按 shareurl 归并，保留发布时间最新的记录
        def to_ts(date_str: str) -> float:
            if not date_str:
                return 0
            try:
                s = str(date_str).strip()
                from datetime import datetime
                try:
                    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").timestamp()
                except Exception:
                    pass
                try:
                    return datetime.strptime(s, "%Y-%m-%d").timestamp()
                except Exception:
                    pass
                try:
                    s2 = s.replace('Z', '+00:00')
                    return datetime.fromisoformat(s2).timestamp()
                except Exception:
                    return 0
            except Exception:
                return 0

        by_url = {}
        for item in cleaned:
            try:
                url = item.get("shareurl", "")
                if not url:
                    continue
                existed = by_url.get(url)
                if not existed:
                    by_url[url] = item
                else:
                    # 比较 publish_date（若不存在则视为0）
                    if to_ts(item.get("publish_date")) > to_ts(existed.get("publish_date")):
                        by_url[url] = item
            except Exception:
                continue

        unique_results = list(by_url.values())
        return {"success": True, "data": unique_results}
