"""Streamlit workflow for matching, saving and sharing one resource request."""

import re
from urllib.parse import parse_qs, urlencode, urlsplit

import streamlit as st

import work_queue
from resources import Resource, ResourceDB

PROVIDERS = {
    "quark": ("夸克网盘", "pan.quark.cn"),
    "baidu": ("百度网盘", "pan.baidu.com"),
}


def _parse_https(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.hostname and parsed.username is None and parsed.port is None:
            return parsed
    except ValueError:
        pass
    return None


def _share_provider(url):
    parsed = _parse_https(url)
    if not parsed:
        return None
    for provider, (_, host) in PROVIDERS.items():
        if parsed.netloc.lower() == host and re.fullmatch(r"/s/[\w-]+/?", parsed.path, re.ASCII):
            return provider
    return None


def _choose_resource(task, provider, resources):
    url = task["url"]
    label, host = PROVIDERS[provider]
    matches = [resource for resource, _ in resources.match(f"{task['title']} {task['snippet']}",
                                                            top_k=len(resources.resources))
               if _share_provider(resource.url) == provider]
    if matches:
        index = st.selectbox("资源库匹配", range(len(matches)),
                             format_func=lambda i: matches[i].category, key=f"match:{url}:{provider}")
        if st.button("使用此资源"):
            work_queue.attach_resource(url, provider, matches[index].url)
            st.rerun()

    with st.form(f"candidate:{url}:{provider}"):
        candidate = st.text_input("候选资源链接", value=task["candidate"])
        if st.form_submit_button("保存候选"):
            candidate = candidate.strip()
            if _parse_https(candidate):
                work_queue.record_candidate(url, provider, candidate)
                st.rerun()
            st.error("请输入完整的 HTTPS 资源链接。")

    if task["candidate"] and _parse_https(task["candidate"]):
        st.link_button("打开已保存的候选资源", task["candidate"])
    search_query = urlencode({"wd": f"site:{host} {task['title']}"})
    st.link_button(f"搜索{label}分享", f"https://www.baidu.com/s?{search_query}")
    st.link_button(f"打开{label}", f"https://{host}/")
    st.caption(f"在{label}完成转存或上传，创建分享链接后填在这里。")
    with st.form(f"saved-resource:{url}:{provider}"):
        share_url = st.text_input(f"我的{label}分享链接")
        password = st.text_input("提取码（选填）")
        name = st.text_input("资源名称", value=task["title"])
        keywords = st.text_input("资源库关键词（用逗号分隔）", value=task["title"])
        if st.form_submit_button("保存分享并生成回答", type="primary"):
            share_url = share_url.strip()
            if _share_provider(share_url) != provider or not name.strip():
                st.error(f"请输入有效的{label}分享链接和资源名称。")
                return
            tags = [tag.strip() for tag in re.split(r"[,，]", keywords) if tag.strip()]
            embedded_password = parse_qs(urlsplit(share_url).query).get("pwd", [""])[0]
            resources.save_share(Resource(name.strip(), tags, share_url, password.strip() or embedded_password, ""))
            work_queue.attach_resource(url, provider, share_url)
            st.rerun()


def render_workflow():
    st.header("资源处理")
    tasks = {row["url"]: row for row in work_queue.list_requests()}
    if not tasks:
        st.info("先在「问题检索」里采集求资源的问题。")
        return

    url = st.selectbox("采集到的问题", list(tasks), key="workflow_question", format_func=lambda key:
                       f"{'已回答' if tasks[key]['answered'] else '待处理'} · {tasks[key]['title']}")
    task = tasks[url]
    st.link_button("打开原问题", url)
    if task["snippet"]:
        st.caption(task["snippet"])

    if task["answered"]:
        st.success("已标记为已回答。")
        return

    resources = ResourceDB()
    share_url = task["share_url"]
    resource = next((item for item in resources.resources if item.url == share_url), None) if share_url else None
    if resource:
        st.code(resource.build_answer_text(task["title"]), language="text")
        st.caption("复制上面的回答，到原问题页面提交。确认发布后再标记完成。")
        if st.button("标记为已回答"):
            work_queue.record_answer(url, share_url)
            st.rerun()
        return

    provider = st.selectbox("保存到网盘", list(PROVIDERS),
                            index=list(PROVIDERS).index(task["provider"]),
                            format_func=lambda key: PROVIDERS[key][0], key=f"provider:{url}")
    if share_url:
        st.warning("原关联的分享链接已从资源库移除，请重新保存。")
    _choose_resource(task, provider, resources)
