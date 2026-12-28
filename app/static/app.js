const state = {
  projects: [],
  providers: null,
  currentProject: null,
  activeView: "script",
  pollTimer: null,
  busy: false,
};

const RUNNING_STATUSES = new Set([
  "SCRIPTING",
  "GENERATING_IMAGES",
  "GENERATING_VIDEOS",
  "COMPOSING",
]);

const STATUS_LABELS = {
  DRAFT: "草稿",
  SCRIPTING: "脚本拆镜中…",
  SCRIPT_REVIEW: "待审分镜",
  GENERATING_IMAGES: "并行生图中…",
  IMAGES_REVIEW: "待选首帧",
  GENERATING_VIDEOS: "并行生视频中…",
  VIDEOS_REVIEW: "待审视频",
  COMPOSING: "FFmpeg 合成中…",
  COMPLETED: "已完成",
  FAILED: "已失败",
};

function esc(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), 2800);
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      detail = body.detail || detail;
    } catch {}
    throw new Error(detail);
  }
  return res.json();
}

function inferViewFromStatus(status) {
  if (["DRAFT", "SCRIPTING", "SCRIPT_REVIEW"].includes(status)) return "script";
  if (["GENERATING_IMAGES", "IMAGES_REVIEW"].includes(status)) return "images";
  if (["GENERATING_VIDEOS", "VIDEOS_REVIEW"].includes(status)) return "videos";
  if (["COMPOSING", "COMPLETED"].includes(status)) return "final";
  return state.activeView || "script";
}

function renderProviders() {
  if (!state.providers) return;
  const pill = document.getElementById("provider-mode-pill");
  const rt = state.providers.runtime;
  pill.textContent = rt.real_active_providers > 0 ? `${rt.real_active_providers} 个真实 API` : "Mock 演示";
  pill.className = "pill " + (rt.real_active_providers > 0 ? "pill-live" : "pill-mock");

  const container = document.getElementById("provider-status");
  const caps = state.providers.capabilities;
  container.innerHTML = Object.entries(caps)
    .map(([cap, items]) => {
      const rows = items
        .map((p) => {
          const dotClass = p.configured ? (p.is_mock ? "dot-mock" : "dot-live") : "dot-off";
          const tag = p.configured ? (p.is_mock ? "兜底" : "就绪") : "未配Key";
          return `<div class="provider-row ${p.configured ? "live" : ""}">
            <span><i class="dot ${dotClass}"></i>${esc(p.label)}</span>
            <small>${tag}</small>
          </div>`;
        })
        .join("");
      return `<div class="provider-group">
        <div class="provider-group-title">${esc(cap)}</div>
        ${rows}
      </div>`;
    })
    .join("");
}

function renderProjectList() {
  const container = document.getElementById("project-list");
  if (!state.projects.length) {
    container.innerHTML = `<div class="empty-hint">暂无项目，点击上方按钮创建</div>`;
    return;
  }
  const activeId = state.currentProject?.id;
  container.innerHTML = state.projects
    .map((p) => {
      const label = STATUS_LABELS[p.status] || p.status;
      return `<button class="project-item ${p.id === activeId ? "active" : ""}" data-id="${esc(p.id)}">
        <div class="project-item-title">${esc(p.title)}</div>
        <div class="project-item-sub">
          <span>${p.shot_count} 镜 · ${esc(p.aspect_ratio)} · ${esc(p.routing_mode)}</span>
          <span>${esc(label)}</span>
        </div>
      </button>`;
    })
    .join("");

  container.querySelectorAll(".project-item").forEach((btn) => {
    btn.addEventListener("click", () => loadProject(btn.dataset.id, true));
  });
}

function updatePipelineBar(project) {
  const bar = document.getElementById("pipeline-bar");
  const idxMap = {
    DRAFT: 0, SCRIPTING: 0, SCRIPT_REVIEW: 0,
    GENERATING_IMAGES: 1, IMAGES_REVIEW: 1,
    GENERATING_VIDEOS: 2, VIDEOS_REVIEW: 2,
    COMPOSING: 3, COMPLETED: 4, FAILED: -1,
  };
  const currentIdx = idxMap[project.status] ?? 0;
  const views = ["script", "images", "videos", "final"];
  bar.querySelectorAll(".stage-step").forEach((btn, i) => {
    btn.classList.toggle("active", btn.dataset.view === state.activeView);
    btn.classList.toggle("done", i < currentIdx);
    btn.onclick = () => {
      state.activeView = views[i];
      renderCurrentProject();
    };
  });
}

function providerOptionsHtml(capability) {
  const list = state.providers?.capabilities?.[capability] || [];
  const active = list.filter((p) => p.configured);
  const opts = ['<option value="">自动路由（Failover / Race）</option>'];
  active.forEach((p) => {
    opts.push(`<option value="${esc(p.name)}">指定: ${esc(p.label)}</option>`);
  });
  return opts.join("");
}

function renderScriptView(project) {
  const isRunning = project.status === "SCRIPTING";
  const sb = project.style_bible || {
    art_style: "", color_palette: "", lighting: "", character_sheet: "", negative_prompt: "",
  };
  if (isRunning) {
    return `<div class="spinner-box">
      <div class="spinner"></div>
      <span>编剧 Worker 正在拆解主题、构建画风圣经与 ${project.shot_count} 个分镜脚本…</span>
    </div>`;
  }

  const shotsHtml = (project.shots || [])
    .map(
      (s, idx) => `<div class="shot-card" data-shot-id="${esc(s.id)}">
        <div class="shot-card-head">
          <span class="shot-seq">SHOT ${String(s.seq).padStart(2, "0")}</span>
          <input class="s-duration" type="number" step="0.5" min="1.5" max="15" value="${s.duration_sec}" style="width:92px" title="时长(秒)" />
        </div>
        <label class="field"><span>镜头标题</span><input class="s-title" type="text" value="${esc(s.title)}" /></label>
        <label class="field"><span>画面提示词（Visual Prompt）</span><textarea class="s-visual" rows="3">${esc(s.visual_prompt)}</textarea></label>
        <label class="field"><span>运镜与动态（Motion Prompt）</span><input class="s-motion" type="text" value="${esc(s.motion_prompt)}" /></label>
        <label class="field"><span>旁白 / 字幕</span><input class="s-narration" type="text" value="${esc(s.narration)}" /></label>
      </div>`
    )
    .join("");

  return `
    <div class="stage-toolbar">
      <h3>Stage 1 · 脚本拆镜与画风圣经（人工卡点 #1）</h3>
      <div class="toolbar-actions">
        <button id="btn-save-script" class="btn btn-ghost">保存修订</button>
        <button id="btn-approve-script" class="btn btn-success">批准分镜 → 批量生图</button>
      </div>
    </div>
    <div class="panel-card">
      <h4>全局画风圣经（Style Bible — 自动注入所有分镜保证跨镜一致性）</h4>
      <div class="form-grid">
        <label class="field"><span>画风定义</span><input id="sb-art" type="text" value="${esc(sb.art_style)}" /></label>
        <label class="field"><span>色彩方案</span><input id="sb-palette" type="text" value="${esc(sb.color_palette)}" /></label>
        <label class="field"><span>光影氛围</span><input id="sb-lighting" type="text" value="${esc(sb.lighting)}" /></label>
        <label class="field"><span>角色一致性锚点</span><input id="sb-char" type="text" value="${esc(sb.character_sheet)}" /></label>
      </div>
      <label class="field"><span>反向提示词（Negative Prompt）</span><input id="sb-neg" type="text" value="${esc(sb.negative_prompt)}" /></label>
    </div>
    <div class="shot-grid" id="script-shots-grid">${shotsHtml}</div>
  `;
}

function renderImagesView(project) {
  const isRunning = project.status === "GENERATING_IMAGES";
  const allHaveImage = (project.shots || []).length > 0 && project.shots.every((s) => s.selected_image_id);
  const portraitClass = project.aspect_ratio === "9:16" ? "portrait" : "";

  const spinner = isRunning
    ? `<div class="spinner-box" style="margin-bottom:14px">
        <div class="spinner"></div>
        <span>生图 Worker 正在并发绘制所有首帧关键帧（模式: ${esc(project.routing_mode)}）…</span>
      </div>`
    : "";

  const cards = (project.shots || [])
    .map((s) => {
      const selected = s.images.find((a) => a.id === s.selected_image_id) || s.images[0];
      const preview = selected
        ? `<img class="media-preview ${portraitClass}" src="${esc(selected.url_path)}?t=${encodeURIComponent(selected.created_at)}" alt="${esc(s.title)}" />`
        : `<div class="media-preview ${portraitClass}" style="display:grid;place-items:center;color:#64748b;font-size:13px;">尚未生成首帧</div>`;
      const chips = s.images
        .map((img, i) => {
          const isSel = img.id === s.selected_image_id;
          const vLabel = img.meta?.variant_label ? ` ${img.meta.variant_label}` : ` #${i + 1}`;
          return `<button class="candidate-chip ${isSel ? "selected" : ""}" data-shot="${esc(s.id)}" data-asset="${esc(img.id)}">
            ${isSel ? "✓ " : ""}${esc(img.provider_name)}${vLabel} · ${img.meta?.latency_ms || 0}ms
          </button>`;
        })
        .join("");

      return `<div class="shot-card">
        <div class="shot-card-head">
          <span class="shot-seq">SHOT ${String(s.seq).padStart(2, "0")} · ${esc(s.title)}</span>
          <span class="pill pill-muted">${esc(s.status)}</span>
        </div>
        ${preview}
        <div class="candidate-strip">${chips}</div>
        <div class="shot-actions">
          <select id="img-prov-${esc(s.id)}">${providerOptionsHtml("image")}</select>
          <button class="btn btn-sm btn-regen-img" data-shot="${esc(s.id)}" ${isRunning ? "disabled" : ""}>单镜重抽</button>
        </div>
      </div>`;
    })
    .join("");

  return `
    <div class="stage-toolbar">
      <h3>Stage 2 · 风格一致性首帧选优（人工卡点 #2）</h3>
      <div class="toolbar-actions">
        <button id="btn-rerun-all-images" class="btn btn-ghost" ${isRunning ? "disabled" : ""}>全部重新生成</button>
        <button id="btn-approve-images" class="btn btn-success" ${!allHaveImage || isRunning ? "disabled" : ""}>批准首帧 → 并行生视频</button>
      </div>
    </div>
    ${spinner}
    <div class="shot-grid">${cards}</div>
  `;
}

function renderVideosView(project) {
  const isRunning = project.status === "GENERATING_VIDEOS";
  const allHaveVideo = (project.shots || []).length > 0 && project.shots.every((s) => s.selected_video_id);
  const portraitClass = project.aspect_ratio === "9:16" ? "portrait" : "";

  const spinner = isRunning
    ? `<div class="spinner-box" style="margin-bottom:14px">
        <div class="spinner"></div>
        <span>视频 Worker 正在基于首帧并行生成动态镜头（限流将自动切换备用渠道）…</span>
      </div>`
    : "";

  const cards = (project.shots || [])
    .map((s) => {
      const selected = s.videos.find((a) => a.id === s.selected_video_id) || s.videos[0];
      const preview = selected
        ? `<video class="media-preview ${portraitClass}" controls preload="metadata" src="${esc(selected.url_path)}"></video>`
        : `<div class="media-preview ${portraitClass}" style="display:grid;place-items:center;color:#64748b;font-size:13px;">尚未生成视频片段</div>`;
      const chips = s.videos
        .map((vid, i) => {
          const isSel = vid.id === s.selected_video_id;
          const vLabel = vid.meta?.variant_label ? ` ${vid.meta.variant_label}` : ` #${i + 1}`;
          return `<button class="candidate-chip ${isSel ? "selected" : ""}" data-shot="${esc(s.id)}" data-asset="${esc(vid.id)}">
            ${isSel ? "✓ " : ""}${esc(vid.provider_name)}${vLabel} · ${vid.meta?.motion_mode || ""}
          </button>`;
        })
        .join("");

      return `<div class="shot-card">
        <div class="shot-card-head">
          <span class="shot-seq">SHOT ${String(s.seq).padStart(2, "0")} · ${esc(s.title)}</span>
          <span class="pill pill-muted">${s.duration_sec}s</span>
        </div>
        ${preview}
        <div class="field" style="margin-bottom:0">
          <span>运镜指令</span>
          <input id="vid-prompt-${esc(s.id)}" type="text" value="${esc(s.motion_prompt)}" />
        </div>
        <div class="candidate-strip">${chips}</div>
        <div class="shot-actions">
          <select id="vid-prov-${esc(s.id)}">${providerOptionsHtml("video")}</select>
          <button class="btn btn-sm btn-regen-vid" data-shot="${esc(s.id)}" ${isRunning ? "disabled" : ""}>单镜重生成</button>
        </div>
      </div>`;
    })
    .join("");

  return `
    <div class="stage-toolbar">
      <h3>Stage 3 · 并行图生视频预览（人工卡点 #3）</h3>
      <div class="toolbar-actions">
        <button id="btn-rerun-all-videos" class="btn btn-ghost" ${isRunning ? "disabled" : ""}>全部重新生成</button>
        <button id="btn-approve-compose" class="btn btn-success" ${!allHaveVideo || isRunning ? "disabled" : ""}>批准视频 → FFmpeg 合成成片</button>
      </div>
    </div>
    ${spinner}
    <div class="shot-grid">${cards}</div>
  `;
}

function renderFinalView(project) {
  const isRunning = project.status === "COMPOSING";
  const finalAsset = (project.project_assets || []).find((a) => a.kind === "final_video");
  if (isRunning) {
    return `<div class="spinner-box">
      <div class="spinner"></div>
      <span>FFmpeg 正在执行归一化、xfade 转场拼接、BGM/音轨混音与中文字幕烧录…</span>
    </div>`;
  }
  if (!project.final_video_url) {
    return `<div class="panel-card">
      <p class="empty-hint">尚未合成成片。请先完成 Stage 3 并点击「批准视频 → FFmpeg 合成成片」。</p>
    </div>`;
  }
  const meta = finalAsset?.meta || {};
  return `
    <div class="stage-toolbar">
      <h3>Stage 4 · 最终成片交付</h3>
      <div class="toolbar-actions">
        <button id="btn-recompose" class="btn btn-ghost">重新合成</button>
        <a class="btn btn-primary" href="${esc(project.final_video_url)}" download="${esc(project.title)}.mp4">下载 MP4</a>
        ${project.subtitle_url ? `<a class="btn btn-ghost" href="${esc(project.subtitle_url)}" download="subtitles.srt">下载字幕 .srt</a>` : ""}
      </div>
    </div>
    <div class="final-player-wrap">
      <video controls autoplay muted src="${esc(project.final_video_url)}?v=${encodeURIComponent(project.updated_at)}"></video>
    </div>
    <div class="final-stats">
      <div class="stat-box"><small>成片时长</small><strong>${meta.duration_sec ? meta.duration_sec + " s" : "-"}</strong></div>
      <div class="stat-box"><small>分辨率</small><strong>${meta.width ? meta.width + "×" + meta.height : esc(project.aspect_ratio)}</strong></div>
      <div class="stat-box"><small>转场时长</small><strong>${meta.transition_sec != null ? meta.transition_sec + " s" : "-"}</strong></div>
      <div class="stat-box"><small>分镜数量</small><strong>${project.shot_count} 镜</strong></div>
      <div class="stat-box"><small>字幕烧录</small><strong>${project.options?.burn_subtitles ? "已烧录" : "未烧录"}</strong></div>
    </div>
  `;
}

function renderLogs(project) {
  const list = document.getElementById("log-list");
  const logs = project.logs || [];
  if (!logs.length) {
    list.innerHTML = `<div class="empty-hint">暂无调度日志</div>`;
    return;
  }
  list.innerHTML = logs
    .map((l) => {
      const time = (l.created_at || "").slice(11, 19);
      return `<div class="log-line log-level-${esc(l.level)}">
        <span class="log-time">${esc(time)}</span>
        <span class="log-stage">[${esc(l.stage)}]</span>
        <span>${esc(l.message)}</span>
      </div>`;
    })
    .join("");
  list.scrollTop = list.scrollHeight;
}

function bindStageEvents(project) {
  const saveBtn = document.getElementById("btn-save-script");
  const approveScriptBtn = document.getElementById("btn-approve-script");

  const collectStoryboardPayload = () => {
    const cards = [...document.querySelectorAll("#script-shots-grid .shot-card")];
    const shots = cards.map((card, i) => ({
      id: card.dataset.shotId || null,
      seq: i + 1,
      title: card.querySelector(".s-title").value.trim(),
      visual_prompt: card.querySelector(".s-visual").value.trim(),
      motion_prompt: card.querySelector(".s-motion").value.trim(),
      narration: card.querySelector(".s-narration").value.trim(),
      duration_sec: parseFloat(card.querySelector(".s-duration").value) || 4.0,
    }));
    return {
      style_bible: {
        art_style: document.getElementById("sb-art").value.trim(),
        color_palette: document.getElementById("sb-palette").value.trim(),
        lighting: document.getElementById("sb-lighting").value.trim(),
        character_sheet: document.getElementById("sb-char").value.trim(),
        negative_prompt: document.getElementById("sb-neg").value.trim(),
      },
      shots,
    };
  };

  if (saveBtn) {
    saveBtn.onclick = async () => {
      try {
        const updated = await api(`/api/projects/${project.id}/storyboard`, {
          method: "PUT",
          body: JSON.stringify(collectStoryboardPayload()),
        });
        state.currentProject = updated;
        renderCurrentProject();
        showToast("已保存画风圣经与分镜修改");
      } catch (err) {
        showToast("保存失败: " + err.message);
      }
    };
  }

  if (approveScriptBtn) {
    approveScriptBtn.onclick = async () => {
      try {
        await api(`/api/projects/${project.id}/storyboard`, {
          method: "PUT",
          body: JSON.stringify(collectStoryboardPayload()),
        });
        const updated = await api(`/api/projects/${project.id}/approve-script`, { method: "POST" });
        state.currentProject = updated;
        state.activeView = "images";
        renderCurrentProject();
        schedulePoll();
        showToast("已批准分镜，正在并行生成首帧图…");
      } catch (err) {
        showToast("操作失败: " + err.message);
      }
    };
  }

  document.querySelectorAll(".candidate-chip").forEach((chip) => {
    chip.onclick = async () => {
      try {
        const updated = await api(
          `/api/projects/${project.id}/shots/${chip.dataset.shot}/select-asset`,
          { method: "POST", body: JSON.stringify({ asset_id: chip.dataset.asset }) }
        );
        state.currentProject = updated;
        renderCurrentProject();
      } catch (err) {
        showToast("切换候选失败: " + err.message);
      }
    };
  });

  document.querySelectorAll(".btn-regen-img").forEach((btn) => {
    btn.onclick = async () => {
      const sid = btn.dataset.shot;
      const prov = document.getElementById(`img-prov-${sid}`)?.value || null;
      btn.disabled = true;
      btn.textContent = "重抽中…";
      try {
        const updated = await api(`/api/projects/${project.id}/shots/${sid}/regenerate-image`, {
          method: "POST",
          body: JSON.stringify({ provider_override: prov }),
        });
        state.currentProject = updated;
        renderCurrentProject();
        showToast("单镜首帧重抽完成");
      } catch (err) {
        showToast("重抽失败: " + err.message);
        btn.disabled = false;
        btn.textContent = "单镜重抽";
      }
    };
  });

  const rerunImgBtn = document.getElementById("btn-rerun-all-images");
  if (rerunImgBtn) {
    rerunImgBtn.onclick = async () => {
      try {
        state.currentProject = await api(`/api/projects/${project.id}/approve-script`, { method: "POST" });
        renderCurrentProject();
        schedulePoll();
      } catch (err) {
        showToast(err.message);
      }
    };
  }

  const approveImagesBtn = document.getElementById("btn-approve-images");
  if (approveImagesBtn) {
    approveImagesBtn.onclick = async () => {
      try {
        state.currentProject = await api(`/api/projects/${project.id}/approve-images`, { method: "POST" });
        state.activeView = "videos";
        renderCurrentProject();
        schedulePoll();
        showToast("已批准首帧，正在并行生成视频…");
      } catch (err) {
        showToast("操作失败: " + err.message);
      }
    };
  }

  document.querySelectorAll(".btn-regen-vid").forEach((btn) => {
    btn.onclick = async () => {
      const sid = btn.dataset.shot;
      const prov = document.getElementById(`vid-prov-${sid}`)?.value || null;
      const prompt = document.getElementById(`vid-prompt-${sid}`)?.value || null;
      btn.disabled = true;
      btn.textContent = "生成中…";
      try {
        const updated = await api(`/api/projects/${project.id}/shots/${sid}/regenerate-video`, {
          method: "POST",
          body: JSON.stringify({ provider_override: prov, prompt_override: prompt }),
        });
        state.currentProject = updated;
        renderCurrentProject();
        showToast("单镜视频重生成完成");
      } catch (err) {
        showToast("重生成失败: " + err.message);
        btn.disabled = false;
        btn.textContent = "单镜重生成";
      }
    };
  });

  const rerunVidBtn = document.getElementById("btn-rerun-all-videos");
  if (rerunVidBtn) {
    rerunVidBtn.onclick = async () => {
      try {
        state.currentProject = await api(`/api/projects/${project.id}/approve-images`, { method: "POST" });
        renderCurrentProject();
        schedulePoll();
      } catch (err) {
        showToast(err.message);
      }
    };
  }

  const composeBtn = document.getElementById("btn-approve-compose");
  if (composeBtn) {
    composeBtn.onclick = async () => {
      try {
        state.currentProject = await api(`/api/projects/${project.id}/compose`, { method: "POST" });
        state.activeView = "final";
        renderCurrentProject();
        schedulePoll();
        showToast("开始执行 FFmpeg 多镜合成…");
      } catch (err) {
        showToast("操作失败: " + err.message);
      }
    };
  }

  const recomposeBtn = document.getElementById("btn-recompose");
  if (recomposeBtn) {
    recomposeBtn.onclick = async () => {
      try {
        state.currentProject = await api(`/api/projects/${project.id}/compose`, { method: "POST" });
        renderCurrentProject();
        schedulePoll();
      } catch (err) {
        showToast(err.message);
      }
    };
  }
}

function renderCurrentProject() {
  const project = state.currentProject;
  const welcome = document.getElementById("welcome-view");
  const header = document.getElementById("project-header");
  const bar = document.getElementById("pipeline-bar");
  const content = document.getElementById("stage-content");
  const logPanel = document.getElementById("log-panel");
  const errBanner = document.getElementById("error-banner");

  if (!project) {
    welcome.classList.remove("hidden");
    header.classList.add("hidden");
    bar.classList.add("hidden");
    content.classList.add("hidden");
    logPanel.classList.add("hidden");
    errBanner.classList.add("hidden");
    return;
  }

  welcome.classList.add("hidden");
  header.classList.remove("hidden");
  bar.classList.remove("hidden");
  content.classList.remove("hidden");
  logPanel.classList.remove("hidden");

  document.getElementById("proj-title").textContent = project.title;
  const badge = document.getElementById("proj-status-badge");
  badge.textContent = STATUS_LABELS[project.status] || project.status;
  badge.className = `status-badge status-${project.status}`;
  document.getElementById("proj-meta").textContent =
    `${project.shot_count} 镜 · ${project.aspect_ratio} · ${project.style_preset} · 路由: ${project.routing_mode}`;

  if (project.error_message) {
    errBanner.textContent = `错误：${project.error_message}`;
    errBanner.classList.remove("hidden");
  } else {
    errBanner.classList.add("hidden");
  }

  updatePipelineBar(project);

  if (state.activeView === "script") content.innerHTML = renderScriptView(project);
  else if (state.activeView === "images") content.innerHTML = renderImagesView(project);
  else if (state.activeView === "videos") content.innerHTML = renderVideosView(project);
  else content.innerHTML = renderFinalView(project);

  bindStageEvents(project);
  renderLogs(project);
  renderProjectList();

  const pollingDot = document.getElementById("polling-indicator");
  pollingDot.classList.toggle("hidden", !RUNNING_STATUSES.has(project.status));
}

function schedulePoll() {
  clearTimeout(state.pollTimer);
  const proj = state.currentProject;
  if (!proj || !RUNNING_STATUSES.has(proj.status)) return;
  state.pollTimer = setTimeout(async () => {
    try {
      const prevStatus = state.currentProject?.status;
      const latest = await api(`/api/projects/${proj.id}`);
      state.currentProject = latest;
      if (prevStatus !== latest.status) {
        state.activeView = inferViewFromStatus(latest.status);
        await refreshProjectsList();
      }
      renderCurrentProject();
      schedulePoll();
    } catch {
      schedulePoll();
    }
  }, 1500);
}

async function refreshProjectsList() {
  state.projects = await api("/api/projects");
  renderProjectList();
}

async function loadProject(projectId, autoSwitchView = false) {
  const detail = await api(`/api/projects/${projectId}`);
  state.currentProject = detail;
  if (autoSwitchView) state.activeView = inferViewFromStatus(detail.status);
  renderCurrentProject();
  schedulePoll();
}

function openCreateModal() {
  document.getElementById("create-modal").classList.remove("hidden");
}
function closeCreateModal() {
  document.getElementById("create-modal").classList.add("hidden");
}

const pendingClearKeys = new Set();

function closeSettingsModal() {
  document.getElementById("settings-modal").classList.add("hidden");
}

async function openSettingsModal() {
  pendingClearKeys.clear();
  try {
    const data = await api("/api/settings/env");
    const pathsEl = document.getElementById("settings-paths");
    pathsEl.innerHTML =
      `<div>数据目录：${esc(data.data_dir)}</div>` +
      `<div>配置文件：${esc(data.env_path)}</div>` +
      `<div>FFmpeg：${esc(data.ffmpeg_path)}</div>`;

    const grouped = {};
    (data.fields || []).forEach((f) => {
      (grouped[f.group] = grouped[f.group] || []).push(f);
    });

    const form = document.getElementById("settings-form");
    form.innerHTML = Object.entries(grouped)
      .map(([group, fields]) => {
        const rows = fields
          .map((f) => {
            if (f.secret) {
              const badge = f.is_set
                ? `<span class="pill pill-live">已配置 ${esc(f.masked_value)}</span>`
                : `<span class="pill pill-muted">未配置</span>`;
              const clearBtn = f.is_set
                ? `<button type="button" class="btn btn-sm btn-danger-ghost btn-clear-key" data-key="${esc(f.key)}">清空</button>`
                : "";
              return `<div class="field">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
                  <span>${esc(f.label)}</span>${badge}
                </div>
                <div class="secret-row">
                  <input type="password" name="${esc(f.key)}" placeholder="${f.is_set ? "留空则保留现有密钥" : "粘贴 API Key"}" autocomplete="off" />
                  ${clearBtn}
                </div>
              </div>`;
            }
            return `<label class="field">
              <span>${esc(f.label)}</span>
              <input type="text" name="${esc(f.key)}" value="${esc(f.value)}" placeholder="${esc(f.default)}" />
            </label>`;
          })
          .join("");
        return `<div class="settings-group-title">${esc(group)}</div>${rows}`;
      })
      .join("");

    form.querySelectorAll(".btn-clear-key").forEach((btn) => {
      btn.onclick = () => {
        const k = btn.dataset.key;
        if (pendingClearKeys.has(k)) {
          pendingClearKeys.delete(k);
          btn.textContent = "清空";
        } else {
          pendingClearKeys.add(k);
          btn.textContent = "将清空";
        }
      };
    });

    document.getElementById("settings-modal").classList.remove("hidden");
  } catch (err) {
    showToast("读取配置失败: " + err.message);
  }
}

async function init() {
  document.getElementById("btn-open-create").onclick = openCreateModal;
  document.getElementById("btn-welcome-create").onclick = openCreateModal;
  document.getElementById("btn-close-modal").onclick = closeCreateModal;
  document.getElementById("btn-cancel-modal").onclick = closeCreateModal;
  document.getElementById("btn-refresh-list").onclick = refreshProjectsList;
  document.getElementById("btn-open-settings").onclick = openSettingsModal;
  document.getElementById("btn-close-settings").onclick = closeSettingsModal;
  document.getElementById("btn-cancel-settings").onclick = closeSettingsModal;

  document.getElementById("settings-form").onsubmit = async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const values = {};
    for (const [k, v] of fd.entries()) {
      values[k] = String(v);
    }
    try {
      const resp = await api("/api/settings/env", {
        method: "PUT",
        body: JSON.stringify({ values, clear_keys: [...pendingClearKeys] }),
      });
      state.providers = resp.providers;
      renderProviders();
      closeSettingsModal();
      showToast("API 配置已保存并热生效！");
    } catch (err) {
      showToast("保存配置失败: " + err.message);
    }
  };

  document.getElementById("btn-delete-project").onclick = async () => {
    const p = state.currentProject;
    if (!p) return;
    if (!confirm(`确认删除项目「${p.title}」及其所有生成文件吗？`)) return;
    await api(`/api/projects/${p.id}`, { method: "DELETE" });
    state.currentProject = null;
    clearTimeout(state.pollTimer);
    await refreshProjectsList();
    renderCurrentProject();
    showToast("项目已删除");
  };

  document.getElementById("create-form").onsubmit = async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const payload = {
      title: fd.get("title"),
      topic: fd.get("topic"),
      shot_count: Number(fd.get("shot_count") || 4),
      aspect_ratio: fd.get("aspect_ratio"),
      style_preset: fd.get("style_preset"),
      routing_mode: fd.get("routing_mode"),
      enable_tts: fd.get("enable_tts") === "on",
      enable_bgm: fd.get("enable_bgm") === "on",
      burn_subtitles: fd.get("burn_subtitles") === "on",
    };
    try {
      const created = await api("/api/projects", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      closeCreateModal();
      e.target.reset();
      state.currentProject = created;
      state.activeView = "script";
      await refreshProjectsList();
      renderCurrentProject();
      schedulePoll();
      showToast("项目已创建，编剧 Worker 已启动！");
    } catch (err) {
      showToast("创建失败: " + err.message);
    }
  };

  state.providers = await api("/api/providers");
  renderProviders();
  await refreshProjectsList();
  if (state.projects.length) {
    await loadProject(state.projects[0].id, true);
  } else {
    renderCurrentProject();
  }
}

init().catch((err) => showToast("初始化失败: " + err.message));
