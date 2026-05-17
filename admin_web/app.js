/**
 * Kiro Gateway Admin Panel
 * Single-file Vue 3 app using Element Plus via CDN.
 */

const { createApp, ref, reactive, computed, onMounted, onUnmounted, watch, h, nextTick } = Vue;
const { ElMessage, ElMessageBox, ElNotification } = ElementPlus;

// ---------------------------------------------------------------------------
// API client
// ---------------------------------------------------------------------------
const API_BASE = "/admin/api";

async function api(path, options = {}) {
  const opts = {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    ...options,
  };
  if (opts.body && typeof opts.body !== "string") {
    opts.body = JSON.stringify(opts.body);
  }
  const resp = await fetch(API_BASE + path, opts);
  const contentType = resp.headers.get("content-type") || "";
  const data = contentType.includes("application/json") ? await resp.json() : await resp.text();

  if (!resp.ok) {
    const msg = typeof data === "object" ? (data.detail || data.message || JSON.stringify(data)) : data;
    const err = new Error(msg);
    err.status = resp.status;
    err.data = data;
    throw err;
  }
  return data;
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
function fmtTime(ts) {
  if (!ts) return "-";
  return new Date(ts * 1000).toLocaleString();
}

function fmtDuration(seconds) {
  if (!seconds || seconds <= 0) return "-";
  if (seconds < 60) return `${Math.floor(seconds)}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
  return `${Math.floor(seconds / 86400)}d`;
}

function fmtRelative(ts) {
  if (!ts) return "-";
  const diff = Date.now() / 1000 - ts;
  if (diff < 0) return fmtDuration(-diff) + " 后";
  return fmtDuration(diff) + " 前";
}

function fmtNum(n) {
  if (!n) return "0";
  if (n >= 1_000_000) return (n / 1_000_000).toFixed(1) + "M";
  if (n >= 1_000) return (n / 1_000).toFixed(1) + "k";
  return String(n);
}

const HEALTH_LABEL = {
  healthy: "健康",
  cooldown: "冷却中",
  broken: "熔断",
  recovering: "恢复中",
  disabled: "已禁用",
};

const TYPE_LABEL = {
  json: "Kiro 本地 JSON",
  sqlite: "Kiro SQLite",
  refresh_token: "Refresh Token",
};

const PROVIDER_LABEL = {
  BuilderId: "Builder ID",
  IamIdentityCenter: "IdC",
  SsoToken: "SSO Cookie",
  Social: "Social",
};

const TIER_CONF = {
  FREE:     { label: "FREE",  cls: "badge-tier-free" },
  PRO:      { label: "PRO",   cls: "badge-tier-pro" },
  PRO_PLUS: { label: "PRO+",  cls: "badge-tier-proplus" },
  POWER:    { label: "POWER", cls: "badge-tier-power" },
};

function fmtQuotaPct(cur, lim) {
  if (!lim || lim <= 0) return 0;
  const pct = (cur / lim) * 100;
  return Math.max(0, Math.min(pct, 100));
}
function quotaClass(pct) {
  if (pct >= 95) return "critical";
  if (pct >= 75) return "high";
  return "";
}

const KIRO_JSON_PLACEHOLDER =
  '{\n' +
  '  "refreshToken": "...",\n' +
  '  "accessToken": "...",\n' +
  '  "clientId": "...",\n' +
  '  "clientSecret": "...",\n' +
  '  "region": "us-east-1"\n' +
  '}';

const CREDENTIALS_JSON_PLACEHOLDER =
  '{"accounts":[{"refreshToken":"...","clientId":"...","clientSecret":"...","region":"us-east-1","nickname":"主号"}, ...]}';

const ACCOUNT_IMPORT_METHODS = [
  {
    key: "builder_id",
    icon: "🟣",
    title: "AWS Builder ID（推荐）",
    desc: "扫码/浏览器授权登录 AWS Builder ID 个人账号。",
    hint: [
      "自动创建 OIDC 客户端并发起设备授权。",
      "授权后自动拿到 refresh_token 并保存。",
    ],
  },
  {
    key: "iam_sso",
    icon: "🏢",
    title: "IAM Identity Center（企业 IdC）",
    desc: "使用企业 IdC 的 Start URL 走授权码 + PKCE 流程。",
    hint: [
      "需要你的 IdC 门户 Start URL，例如 <code>https://d-xxxxx.awsapps.com/start</code>。",
      "浏览器登录后，粘贴回调 URL 即可完成。",
    ],
  },
  {
    key: "sso_token",
    icon: "🍪",
    title: "SSO Token Cookie",
    desc: "粘贴浏览器登录 AWS SSO 后拿到的 <code>x-amz-sso_authn</code> Cookie。",
    hint: [
      "适合无法本地登录 Builder ID 的场景（例如容器 / 服务器）。",
      "会为你走 7 步设备授权，自动换回 refresh_token。",
    ],
  },
  {
    key: "kiro_json",
    icon: "📄",
    title: "Kiro 本地 JSON 粘贴",
    desc: "粘贴 Kiro IDE 或 kirocli 产出的单个 token JSON 对象。",
    hint: [
      "支持 camelCase 或 snake_case 字段。",
      "必须包含 <code>refreshToken</code>，含 <code>clientId</code>/<code>clientSecret</code> 的自动按 IdC 刷新。",
    ],
  },
  {
    key: "credentials_json",
    icon: "📦",
    title: "Credentials JSON 批量",
    desc: "粘贴 Kiro-Go 导出的 <code>{\"accounts\":[...]}</code> 或账号数组。",
    hint: [
      "一次导入多个账号，自动跳过无效条目。",
      "兼容 Kiro-Go 账号导出格式。",
    ],
  },
];

// ---------------------------------------------------------------------------
// Login / Change password
// ---------------------------------------------------------------------------
const LoginPage = {
  emits: ["login"],
  setup(_, { emit }) {
    const form = reactive({ username: "admin", password: "" });
    const loading = ref(false);

    async function submit() {
      if (!form.username || !form.password) {
        ElMessage.warning("请填写用户名和密码");
        return;
      }
      loading.value = true;
      try {
        const res = await api("/login", { method: "POST", body: form });
        emit("login", res);
      } catch (e) {
        ElMessage.error(e.message || "登录失败");
      } finally {
        loading.value = false;
      }
    }

    return { form, loading, submit };
  },
  template: `
    <div class="login-wrap">
      <div class="login-card">
        <div class="login-logo">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z" />
          </svg>
        </div>
        <h2 class="login-title">Kiro Gateway</h2>
        <p class="login-subtitle">管理后台 · 请使用管理员账号登录</p>
        <el-form @submit.prevent="submit" label-position="top">
          <el-form-item label="用户名">
            <el-input v-model="form.username" autofocus />
          </el-form-item>
          <el-form-item label="密码">
            <el-input v-model="form.password" type="password" show-password @keyup.enter="submit" />
          </el-form-item>
          <el-button type="primary" :loading="loading" style="width:100%" @click="submit">登录</el-button>
        </el-form>
        <p class="muted" style="text-align:center;margin-top:20px">默认账号 admin / admin · 首次登录需修改密码</p>
      </div>
    </div>
  `,
};

const ChangePasswordPage = {
  emits: ["done"],
  setup(_, { emit }) {
    const form = reactive({ current_password: "", new_password: "", confirm: "" });
    const loading = ref(false);

    async function submit() {
      if (!form.current_password) return ElMessage.warning("请输入当前密码");
      if (form.new_password.length < 6) return ElMessage.warning("新密码至少 6 位");
      if (form.new_password !== form.confirm) return ElMessage.warning("两次新密码不一致");

      loading.value = true;
      try {
        await api("/change-password", {
          method: "POST",
          body: {
            current_password: form.current_password,
            new_password: form.new_password,
          },
        });
        ElMessage.success("密码已修改");
        emit("done");
      } catch (e) {
        ElMessage.error(e.message || "修改失败");
      } finally {
        loading.value = false;
      }
    }

    return { form, loading, submit };
  },
  template: `
    <div class="login-wrap">
      <div class="login-card">
        <h2 class="login-title">修改密码</h2>
        <p class="login-subtitle">首次登录请修改默认密码</p>
        <el-form label-position="top">
          <el-form-item label="当前密码">
            <el-input v-model="form.current_password" type="password" show-password />
          </el-form-item>
          <el-form-item label="新密码">
            <el-input v-model="form.new_password" type="password" show-password />
          </el-form-item>
          <el-form-item label="确认新密码">
            <el-input v-model="form.confirm" type="password" show-password @keyup.enter="submit" />
          </el-form-item>
          <el-button type="primary" :loading="loading" style="width:100%" @click="submit">提交</el-button>
        </el-form>
      </div>
    </div>
  `,
};

// ---------------------------------------------------------------------------
// Dashboard
// ---------------------------------------------------------------------------
const DashboardPage = {
  setup() {
    const loading = ref(false);
    const data = ref(null);
    let trendChart = null;
    let timer = null;

    async function load() {
      loading.value = true;
      try {
        data.value = await api("/dashboard");
        await nextTick();
        renderTrend();
      } catch (e) {
        ElMessage.error(e.message);
      } finally {
        loading.value = false;
      }
    }

    function renderTrend() {
      if (!data.value || !data.value.trend) return;
      const el = document.getElementById("trendChart");
      if (!el) return;
      if (!trendChart) trendChart = echarts.init(el);
      trendChart.setOption({
        tooltip: { trigger: "axis" },
        legend: { data: ["成功", "失败"], top: 0 },
        grid: { left: 40, right: 20, top: 40, bottom: 30 },
        xAxis: {
          type: "category",
          data: data.value.trend.map((d) => d.date.slice(5)),
        },
        yAxis: { type: "value" },
        series: [
          {
            name: "成功",
            type: "line",
            smooth: true,
            itemStyle: { color: "#16a34a" },
            areaStyle: { opacity: 0.1 },
            data: data.value.trend.map((d) => d.success),
          },
          {
            name: "失败",
            type: "line",
            smooth: true,
            itemStyle: { color: "#dc2626" },
            areaStyle: { opacity: 0.1 },
            data: data.value.trend.map((d) => d.failure),
          },
        ],
      });
    }

    onMounted(() => {
      load();
      timer = setInterval(load, 15000);
      window.addEventListener("resize", () => trendChart && trendChart.resize());
    });
    onUnmounted(() => {
      if (timer) clearInterval(timer);
      if (trendChart) trendChart.dispose();
    });

    return { loading, data, fmtTime, fmtNum, HEALTH_LABEL };
  },
  template: `
    <div v-loading="loading">
      <template v-if="data">
        <div class="stat-grid">
          <div class="stat-card">
            <div class="stat-label">启用账号</div>
            <div class="stat-value">{{ data.summary.enabled_accounts }}</div>
          </div>
          <div class="stat-card">
            <div class="stat-label">最近 1 小时请求</div>
            <div class="stat-value neutral">{{ data.summary.last_hour_requests }}</div>
          </div>
          <div class="stat-card">
            <div class="stat-label">今日请求</div>
            <div class="stat-value success">
              {{ data.summary.today_success }}
              <span class="split">/</span>
              <span class="secondary" style="color:var(--danger)">{{ data.summary.today_failure }}</span>
            </div>
          </div>
          <div class="stat-card">
            <div class="stat-label">今日 Tokens</div>
            <div class="stat-value neutral">{{ fmtNum(data.summary.today_tokens) }}</div>
          </div>
        </div>

        <div class="card" style="margin-bottom:16px">
          <h3 class="card-title">近 7 天趋势</h3>
          <div id="trendChart" class="chart"></div>
        </div>

        <div class="card" style="margin-bottom:16px">
          <h3 class="card-title">账号健康一览</h3>
          <el-table :data="data.accounts" size="small" empty-text="尚无账号">
            <el-table-column label="别名" prop="alias" min-width="140" />
            <el-table-column label="类型" width="140">
              <template #default="{ row }">
                <span class="badge badge-muted">{{ row.type }}</span>
              </template>
            </el-table-column>
            <el-table-column label="状态" width="130">
              <template #default="{ row }">
                <span class="health-dot" :class="'health-' + row.health.status"></span>
                {{ HEALTH_LABEL[row.health.status] || row.health.status }}
              </template>
            </el-table-column>
            <el-table-column label="总请求" prop="stats.total_requests" width="100" />
            <el-table-column label="成功" prop="stats.successful_requests" width="100" />
            <el-table-column label="失败" prop="stats.failed_requests" width="100" />
          </el-table>
        </div>

        <div class="card">
          <h3 class="card-title">最近请求</h3>
          <el-table :data="data.recent_logs" size="small" empty-text="暂无请求">
            <el-table-column label="时间" width="180">
              <template #default="{ row }">{{ fmtTime(row.ts) }}</template>
            </el-table-column>
            <el-table-column label="用户" width="120" show-overflow-tooltip>
              <template #default="{ row }">
                <span v-if="row.user_name">{{ row.user_name }}</span>
                <span v-else class="muted">—</span>
              </template>
            </el-table-column>
            <el-table-column label="账号" show-overflow-tooltip>
              <template #default="{ row }">
                {{ row.account_email || row.account_alias || row.account_id }}
              </template>
            </el-table-column>
            <el-table-column label="模型" prop="model" show-overflow-tooltip />
            <el-table-column label="状态" prop="status_code" width="100">
              <template #default="{ row }">
                <el-tag size="small" :type="row.status_code < 400 ? 'success' : 'danger'">
                  {{ row.status_code }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="延迟" width="90">
              <template #default="{ row }">{{ row.latency_ms ? row.latency_ms + 'ms' : '-' }}</template>
            </el-table-column>
            <el-table-column label="Tokens" width="90">
              <template #default="{ row }">{{ row.tokens || '-' }}</template>
            </el-table-column>
            <el-table-column label="错误" prop="error_reason" show-overflow-tooltip />
          </el-table>
        </div>
      </template>
    </div>
  `,
};

// ---------------------------------------------------------------------------
// Accounts page
// ---------------------------------------------------------------------------
const AddAccountDialog = {
  props: { visible: Boolean, editing: Object },
  emits: ["update:visible", "saved"],
  setup(props, { emit }) {
    // mode: 'pick' | 'builder_id' | 'iam_sso' | 'sso_token' | 'kiro_json' | 'credentials_json' | 'edit'
    const mode = ref("pick");
    const busy = ref(false);
    const methods = ACCOUNT_IMPORT_METHODS;

    // Shared-ish form state (not all fields apply to every method)
    const form = reactive({
      alias: "",
      priority: 100,
      weight: 1,
      region: "us-east-1",
      start_url: "",
      json_text: "",
      bearer_token: "",
      callback_url: "",
      profile_arn: "",
      api_region: "",
      proxy_url: "",
      refresh_token: "",
      enabled: true,
    });

    // Builder ID flow
    const builderId = reactive({
      session_id: "",
      user_code: "",
      verification_uri: "",
      interval: 5,
      expires_in: 600,
      account_config: null,
      polling: false,
      status_text: "",
      error: "",
    });
    let pollTimer = null;

    // IdC flow
    const iamSso = reactive({
      session_id: "",
      authorize_url: "",
    });

    const isEdit = computed(() => !!props.editing);

    function resetAll() {
      mode.value = "pick";
      form.alias = "";
      form.priority = 100;
      form.weight = 1;
      form.region = "us-east-1";
      form.start_url = "";
      form.json_text = "";
      form.bearer_token = "";
      form.callback_url = "";
      form.profile_arn = "";
      form.api_region = "";
      form.proxy_url = "";
      form.refresh_token = "";
      form.enabled = true;
      Object.assign(builderId, {
        session_id: "", user_code: "", verification_uri: "",
        interval: 5, expires_in: 600, account_config: null,
        polling: false, status_text: "", error: "",
      });
      iamSso.session_id = "";
      iamSso.authorize_url = "";
      stopPolling();
    }

    function stopPolling() {
      if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
      builderId.polling = false;
    }

    watch(() => props.visible, (v) => {
      if (!v) { stopPolling(); return; }
      if (props.editing) {
        mode.value = "edit";
        form.alias = props.editing.alias || "";
        form.priority = props.editing.priority ?? 100;
        form.weight = Math.max(1, props.editing.weight ?? 1);
        form.enabled = !!props.editing.enabled;
        form.profile_arn = props.editing.config?.profile_arn || "";
        form.api_region = props.editing.config?.api_region || "";
        form.proxy_url = props.editing.config?.proxy_url || "";
        form.region = props.editing.config?.region || "us-east-1";
        form.refresh_token = "";
      } else {
        resetAll();
      }
    });

    function close() {
      emit("update:visible", false);
    }

    function back() { resetAll(); }

    // ----- method pickers -----
    function pickMethod(key) {
      mode.value = key;
      // alias is optional now — backend will fall back to account email
      // (fetched during the post-import refresh_account_info step).
    }

    // ----- Builder ID -----
    async function startBuilderId() {
      busy.value = true;
      builderId.error = "";
      try {
        const res = await api("/auth/builder-id/start", {
          method: "POST", body: { region: form.region || "us-east-1" },
        });
        builderId.session_id = res.session_id;
        builderId.user_code = res.user_code;
        builderId.verification_uri = res.verification_uri;
        builderId.interval = res.interval || 5;
        builderId.expires_in = res.expires_in || 600;
        builderId.status_text = "等待你在浏览器中完成授权...";
        builderId.polling = true;
        pollBuilderId();
      } catch (e) {
        builderId.error = e.message || "启动失败";
      } finally {
        busy.value = false;
      }
    }

    async function pollBuilderId() {
      if (!builderId.polling || !builderId.session_id) return;
      try {
        const res = await api(`/auth/builder-id/poll/${builderId.session_id}`);
        if (res.status === "completed") {
          builderId.account_config = res.account_config;
          builderId.status_text = "授权成功，准备保存账号...";
          builderId.polling = false;
          await finalizeBuilderId();
          return;
        }
        if (res.status === "slow_down") {
          builderId.interval = res.interval || builderId.interval + 5;
          builderId.status_text = `AWS 要求降速，轮询间隔 ${builderId.interval}s...`;
        } else if (res.status === "pending") {
          builderId.status_text = "仍在等待浏览器授权...";
        } else if (res.status === "error") {
          builderId.error = res.error || "授权失败";
          builderId.polling = false;
          return;
        }
        pollTimer = setTimeout(pollBuilderId, (builderId.interval || 5) * 1000);
      } catch (e) {
        builderId.error = e.message || "轮询失败";
        builderId.polling = false;
      }
    }

    async function finalizeBuilderId() {
      busy.value = true;
      try {
        await api("/auth/builder-id/complete", {
          method: "POST",
          body: {
            alias: form.alias,
            account_config: builderId.account_config,
            priority: form.priority,
            weight: form.weight,
            proxy_url: form.proxy_url,
          },
        });
        ElMessage.success("已添加 Builder ID 账号");
        emit("saved");
        close();
      } catch (e) {
        builderId.error = e.message;
      } finally {
        busy.value = false;
      }
    }

    function copyUserCode() {
      if (!builderId.user_code) return;
      navigator.clipboard.writeText(builderId.user_code).then(() => {
        ElMessage.success("User Code 已复制");
      });
    }

    // ----- IdC -----
    async function startIamSso() {
      if (!form.start_url) return ElMessage.warning("请填写 IdC Start URL");
      busy.value = true;
      try {
        const res = await api("/auth/iam-sso/start", {
          method: "POST",
          body: { start_url: form.start_url, region: form.region || "us-east-1" },
        });
        iamSso.session_id = res.session_id;
        iamSso.authorize_url = res.authorize_url;
      } catch (e) {
        ElMessage.error(e.message);
      } finally {
        busy.value = false;
      }
    }

    async function completeIamSso() {
      if (!iamSso.session_id) return ElMessage.warning("请先启动授权");
      if (!form.callback_url) return ElMessage.warning("请粘贴浏览器回调 URL");
      busy.value = true;
      try {
        await api("/auth/iam-sso/complete", {
          method: "POST",
          body: {
            session_id: iamSso.session_id,
            callback_url: form.callback_url,
            alias: form.alias,
            priority: form.priority,
            weight: form.weight,
            proxy_url: form.proxy_url,
          },
        });
        ElMessage.success("已添加 IdC 账号");
        emit("saved");
        close();
      } catch (e) {
        ElMessage.error(e.message);
      } finally {
        busy.value = false;
      }
    }

    function openAuthorizeUrl() {
      if (iamSso.authorize_url) window.open(iamSso.authorize_url, "_blank");
    }

    // ----- SSO Token -----
    async function submitSsoToken() {
      if (!form.bearer_token) return ElMessage.warning("请粘贴 Bearer Token");
      busy.value = true;
      try {
        await api("/auth/sso-token/import", {
          method: "POST",
          body: {
            bearer_token: form.bearer_token,
            alias: form.alias,
            region: form.region || "us-east-1",
            start_url: form.start_url || "https://view.awsapps.com/start",
            priority: form.priority,
            weight: form.weight,
            proxy_url: form.proxy_url,
          },
        });
        ElMessage.success("已通过 SSO Token 导入");
        emit("saved");
        close();
      } catch (e) {
        ElMessage.error(e.message);
      } finally {
        busy.value = false;
      }
    }

    // ----- Kiro JSON paste -----
    async function submitKiroJson() {
      if (!form.json_text.trim()) return ElMessage.warning("请粘贴 JSON");
      let payload;
      try { payload = JSON.parse(form.json_text); }
      catch (e) { return ElMessage.error("JSON 格式错误: " + e.message); }
      busy.value = true;
      try {
        await api("/auth/kiro-local/import", {
          method: "POST",
          body: { alias: form.alias, payload, priority: form.priority, weight: form.weight, proxy_url: form.proxy_url },
        });
        ElMessage.success("已导入");
        emit("saved");
        close();
      } catch (e) {
        ElMessage.error(e.message);
      } finally {
        busy.value = false;
      }
    }

    // ----- Credentials JSON batch -----
    async function submitCredentialsBatch() {
      if (!form.json_text.trim()) return ElMessage.warning("请粘贴 JSON");
      let payload;
      try { payload = JSON.parse(form.json_text); }
      catch (e) { return ElMessage.error("JSON 格式错误: " + e.message); }
      busy.value = true;
      try {
        const res = await api("/auth/credentials/import", {
          method: "POST",
          body: { payload },
        });
        const ok = res.created?.length || 0;
        const skipped = res.skipped?.length || 0;
        ElNotification.success({
          title: "批量导入完成",
          message: `成功 ${ok}，跳过 ${skipped}`,
          duration: 5000,
        });
        emit("saved");
        close();
      } catch (e) {
        ElMessage.error(e.message);
      } finally {
        busy.value = false;
      }
    }

    // ----- Edit existing -----
    async function submitEdit() {
      busy.value = true;
      try {
        const body = {
          alias: form.alias,
          priority: form.priority,
          weight: form.weight,
          enabled: form.enabled,
        };
        // Build config patch only if user changed something concrete.
        const patch = {};
        if (form.refresh_token) patch.refresh_token = form.refresh_token;
        if (form.profile_arn !== (props.editing.config?.profile_arn || "")) {
          patch.profile_arn = form.profile_arn || null;
        }
        if (form.region !== (props.editing.config?.region || "")) {
          patch.region = form.region;
        }
        if (form.api_region !== (props.editing.config?.api_region || "")) {
          patch.api_region = form.api_region || null;
        }
        if (form.proxy_url !== (props.editing.config?.proxy_url || "")) {
          patch.proxy_url = form.proxy_url || null;
        }
        if (Object.keys(patch).length > 0) {
          // Merge with existing safe fields (don't null-out token when not provided).
          const merged = { ...(props.editing.config || {}) };
          // Remove masked fields so they don't overwrite real values.
          if (typeof merged.refresh_token === "string" && merged.refresh_token.includes("...")) {
            delete merged.refresh_token;
          }
          Object.entries(patch).forEach(([k, v]) => {
            if (v === null) delete merged[k];
            else merged[k] = v;
          });
          body.config = merged;
        }
        await api(`/accounts/${props.editing.id}`, { method: "PUT", body });
        ElMessage.success("已更新");
        emit("saved");
        close();
      } catch (e) {
        ElMessage.error(e.message);
      } finally {
        busy.value = false;
      }
    }

    onUnmounted(stopPolling);

    return {
      mode, busy, methods, form, builderId, iamSso, isEdit,
      pickMethod, back, close,
      startBuilderId, copyUserCode,
      startIamSso, completeIamSso, openAuthorizeUrl,
      submitSsoToken, submitKiroJson, submitCredentialsBatch,
      submitEdit,
      kiroJsonPlaceholder: KIRO_JSON_PLACEHOLDER,
      credentialsJsonPlaceholder: CREDENTIALS_JSON_PLACEHOLDER,
    };
  },
  template: `
    <el-dialog
      :model-value="visible" @update:model-value="$emit('update:visible', $event)"
      :title="isEdit ? '编辑账号' : '添加账号'"
      width="680px"
      :close-on-click-modal="false"
      @close="close"
    >
      <!-- ============ PICK ============ -->
      <div v-if="mode === 'pick'">
        <p class="muted" style="margin:0 0 14px">选择一种账号导入方式：</p>
        <div class="type-picker">
          <div v-for="m in methods" :key="m.key" class="type-card" @click="pickMethod(m.key)">
            <div class="type-icon">{{ m.icon }}</div>
            <div class="type-body">
              <div class="type-title">{{ m.title }}</div>
              <div class="type-desc" v-html="m.desc"></div>
              <ul class="type-desc" style="margin:6px 0 0;padding-left:18px">
                <li v-for="(h,i) in m.hint" :key="i" v-html="h"></li>
              </ul>
            </div>
          </div>
        </div>
      </div>

      <!-- ============ BUILDER ID ============ -->
      <div v-else-if="mode === 'builder_id'">
        <div class="hint-box">
          <b>AWS Builder ID（推荐）</b>：自动发起设备授权并轮询，完成后持久化 refresh_token。
        </div>
        <el-form label-width="100px">
          <el-form-item label="别名">
            <el-input v-model="form.alias" placeholder="留空将自动使用账号邮箱" />
          </el-form-item>
          <el-form-item label="Region">
            <el-input v-model="form.region" placeholder="us-east-1" style="max-width:200px" />
          </el-form-item>
          <el-form-item label="优先级">
            <el-input-number v-model="form.priority" :min="0" :max="1000" />
            <span class="muted" style="margin-left:12px">数字越小优先级越高</span>
          </el-form-item>
          <el-form-item label="权重">
            <el-input-number v-model="form.weight" :min="1" :max="10" />
            <span class="muted" style="margin-left:12px">权重越高被选中次数越多</span>
          </el-form-item>
          <el-form-item label="代理 URL">
            <el-input v-model="form.proxy_url" placeholder="http://user:pass@host:port 留空走全局代理" clearable />
          </el-form-item>
        </el-form>

        <div v-if="!builderId.session_id" style="text-align:center;padding:20px 0 8px">
          <el-button type="primary" size="large" :loading="busy" @click="startBuilderId">开始 Builder ID 登录</el-button>
        </div>

        <div v-else class="card" style="margin-top:8px;background:#faf5ff">
          <div style="text-align:center">
            <div class="muted" style="margin-bottom:6px">请在浏览器访问：</div>
            <a :href="builderId.verification_uri" target="_blank"
               style="display:inline-block;word-break:break-all;color:var(--primary);font-size:13px">
              {{ builderId.verification_uri }}
            </a>
            <div class="muted" style="margin:12px 0 4px">并输入 User Code：</div>
            <div style="font-size:26px;font-weight:700;letter-spacing:4px;color:var(--primary);margin-bottom:6px">
              {{ builderId.user_code }}
              <el-button size="small" @click="copyUserCode" style="margin-left:8px">复制</el-button>
            </div>
            <div style="margin-top:12px">
              <el-icon v-if="builderId.polling" class="is-loading"><component :is="'Loading'" /></el-icon>
              <span class="muted" style="margin-left:6px">{{ builderId.status_text }}</span>
            </div>
            <div v-if="builderId.error" style="color:var(--danger);margin-top:10px;font-size:12px">
              ❌ {{ builderId.error }}
            </div>
          </div>
        </div>
      </div>

      <!-- ============ IdC ============ -->
      <div v-else-if="mode === 'iam_sso'">
        <div class="hint-box">
          <b>IAM Identity Center（IdC）</b>：用于企业 SSO。浏览器登录后粘贴完整回调 URL。
        </div>
        <el-form label-width="100px">
          <el-form-item label="别名">
            <el-input v-model="form.alias" placeholder="留空将自动使用账号邮箱" />
          </el-form-item>
          <el-form-item label="Start URL" required>
            <el-input v-model="form.start_url" placeholder="https://d-xxxxx.awsapps.com/start" />
          </el-form-item>
          <el-form-item label="Region">
            <el-input v-model="form.region" placeholder="us-east-1" style="max-width:200px" />
          </el-form-item>
          <el-form-item label="优先级">
            <el-input-number v-model="form.priority" :min="0" :max="1000" />
          </el-form-item>
          <el-form-item label="权重">
            <el-input-number v-model="form.weight" :min="1" :max="10" />
          </el-form-item>
          <el-form-item label="代理 URL">
            <el-input v-model="form.proxy_url" placeholder="http://user:pass@host:port 留空走全局代理" clearable />
          </el-form-item>
        </el-form>

        <div v-if="!iamSso.authorize_url" style="text-align:center;padding:12px 0 4px">
          <el-button type="primary" :loading="busy" @click="startIamSso">生成授权链接</el-button>
        </div>

        <div v-else class="card" style="margin-top:8px;background:#faf5ff">
          <div class="muted" style="margin-bottom:6px">1. 在浏览器打开以下链接并完成登录：</div>
          <el-button size="small" type="primary" @click="openAuthorizeUrl">在浏览器中打开</el-button>
          <div style="font-size:11.5px;color:var(--muted);margin-top:6px;word-break:break-all">
            {{ iamSso.authorize_url }}
          </div>
          <div class="muted" style="margin:16px 0 6px">
            2. 登录后页面会跳转到 <code class="inline-code">http://127.0.0.1/oauth/callback?code=...</code>。
            把完整 URL 复制粘贴到下方：
          </div>
          <el-input v-model="form.callback_url" type="textarea" :rows="2"
            placeholder="http://127.0.0.1/oauth/callback?code=xxx&state=xxx" />
          <div style="text-align:right;margin-top:12px">
            <el-button type="primary" :loading="busy" @click="completeIamSso">完成导入</el-button>
          </div>
        </div>
      </div>

      <!-- ============ SSO TOKEN ============ -->
      <div v-else-if="mode === 'sso_token'">
        <div class="hint-box">
          <b>SSO Token Cookie</b>：从浏览器登录 AWS SSO 后拷贝 <code>x-amz-sso_authn</code> Cookie 值。
          网关会自动走 7 步设备授权把它换成 refresh_token。
        </div>
        <el-form label-width="100px">
          <el-form-item label="别名">
            <el-input v-model="form.alias" placeholder="留空将自动使用账号邮箱" />
          </el-form-item>
          <el-form-item label="Bearer Token" required>
            <el-input v-model="form.bearer_token" type="textarea" :rows="4"
              placeholder="粘贴 x-amz-sso_authn 的值" />
          </el-form-item>
          <el-form-item label="Region">
            <el-input v-model="form.region" placeholder="us-east-1" style="max-width:200px" />
          </el-form-item>
          <el-form-item label="优先级">
            <el-input-number v-model="form.priority" :min="0" :max="1000" />
          </el-form-item>
          <el-form-item label="权重">
            <el-input-number v-model="form.weight" :min="1" :max="10" />
          </el-form-item>
          <el-form-item label="代理 URL">
            <el-input v-model="form.proxy_url" placeholder="http://user:pass@host:port 留空走全局代理" clearable />
          </el-form-item>
        </el-form>
      </div>

      <!-- ============ KIRO JSON ============ -->
      <div v-else-if="mode === 'kiro_json'">
        <div class="hint-box">
          <b>Kiro 本地 JSON 粘贴</b>：支持 Kiro IDE 的 token 文件或 kirocli SQLite 的 token JSON。
          必须包含 <code>refreshToken</code>/<code>refresh_token</code> 字段。
        </div>
        <el-form label-width="100px">
          <el-form-item label="别名">
            <el-input v-model="form.alias" placeholder="留空将自动使用账号邮箱" />
          </el-form-item>
          <el-form-item label="JSON 内容" required>
            <el-input v-model="form.json_text" type="textarea" :rows="10"
              :placeholder="kiroJsonPlaceholder" />
          </el-form-item>
          <el-form-item label="优先级">
            <el-input-number v-model="form.priority" :min="0" :max="1000" />
          </el-form-item>
          <el-form-item label="权重">
            <el-input-number v-model="form.weight" :min="1" :max="10" />
          </el-form-item>
          <el-form-item label="代理 URL">
            <el-input v-model="form.proxy_url" placeholder="http://user:pass@host:port 留空走全局代理" clearable />
          </el-form-item>
        </el-form>
      </div>

      <!-- ============ CREDENTIALS JSON BATCH ============ -->
      <div v-else-if="mode === 'credentials_json'">
        <div class="hint-box">
          <b>Credentials JSON 批量</b>：粘贴 Kiro-Go 导出的 <code>{"accounts":[...]}</code>，或账号数组。
          网关会自动跳过无效条目。
        </div>
        <el-form label-width="100px">
          <el-form-item label="JSON 内容" required>
            <el-input v-model="form.json_text" type="textarea" :rows="14"
              :placeholder="credentialsJsonPlaceholder" />
          </el-form-item>
        </el-form>
      </div>

      <!-- ============ EDIT EXISTING ============ -->
      <div v-else-if="mode === 'edit'">
        <div class="hint-box">
          编辑 <b>{{ editing.alias }}</b>（{{ editing.type }}）。留空 Refresh Token 表示保留原 token 不变。
        </div>
        <el-form label-width="110px">
          <el-form-item label="别名">
            <el-input v-model="form.alias" placeholder="留空将自动使用账号邮箱" />
          </el-form-item>
          <el-form-item label="优先级">
            <el-input-number v-model="form.priority" :min="0" :max="1000" />
          </el-form-item>
          <el-form-item label="权重">
            <el-input-number v-model="form.weight" :min="1" :max="10" />
            <span class="muted" style="margin-left:12px">权重越高被选中次数越多</span>
          </el-form-item>
          <el-form-item label="启用">
            <el-switch v-model="form.enabled" />
          </el-form-item>
          <el-form-item label="Refresh Token">
            <el-input v-model="form.refresh_token" type="textarea" :rows="3"
              placeholder="留空表示保持原 token 不变" />
          </el-form-item>
          <el-form-item label="Profile ARN">
            <el-input v-model="form.profile_arn" placeholder="可选" />
          </el-form-item>
          <el-form-item label="SSO 区域">
            <el-input v-model="form.region" placeholder="us-east-1" />
          </el-form-item>
          <el-form-item label="API 区域">
            <el-input v-model="form.api_region" placeholder="留空自动检测" />
          </el-form-item>
          <el-form-item label="代理 URL">
            <el-input v-model="form.proxy_url" placeholder="http://user:pass@host:port 留空走全局代理" clearable />
          </el-form-item>
        </el-form>
      </div>

      <template #footer>
        <el-button v-if="mode === 'pick'" @click="close">取消</el-button>
        <template v-else-if="mode === 'edit'">
          <el-button @click="close">取消</el-button>
          <el-button type="primary" :loading="busy" @click="submitEdit">保存</el-button>
        </template>
        <template v-else>
          <el-button @click="back">← 返回</el-button>
          <el-button @click="close">取消</el-button>
          <el-button v-if="mode === 'sso_token'" type="primary" :loading="busy" @click="submitSsoToken">导入</el-button>
          <el-button v-else-if="mode === 'kiro_json'" type="primary" :loading="busy" @click="submitKiroJson">导入</el-button>
          <el-button v-else-if="mode === 'credentials_json'" type="primary" :loading="busy" @click="submitCredentialsBatch">批量导入</el-button>
        </template>
      </template>
    </el-dialog>
  `,
};

const AccountsPage = {
  components: { AddAccountDialog },
  setup() {
    const loading = ref(false);
    const accounts = ref([]);
    const addVisible = ref(false);
    const editingRow = ref(null);
    const filterKey = ref("all");
    const searchText = ref("");

    const statsDialogVisible = ref(false);
    const statsAccount = ref(null);
    const statsData = ref(null);
    let statsTrendChart = null;
    let statsModelChart = null;

    const modelsDialogVisible = ref(false);
    const modelsAccount = ref(null);
    const modelsData = ref(null);
    const modelsLoading = ref(false);

    async function load() {
      loading.value = true;
      try {
        const res = await api("/accounts");
        accounts.value = res.items;
      } catch (e) {
        ElMessage.error(e.message);
      } finally {
        loading.value = false;
      }
    }

    const filteredAccounts = computed(() => {
      const kw = searchText.value.trim().toLowerCase();
      return accounts.value.filter((a) => {
        if (filterKey.value === "enabled" && !a.enabled) return false;
        if (filterKey.value === "disabled" && a.enabled) return false;
        if (filterKey.value === "broken" && a.health.status !== "broken") return false;
        if (filterKey.value === "healthy" && a.health.status !== "healthy") return false;
        if (kw) {
          const hay = (a.alias + " " + a.id + " " + a.type).toLowerCase();
          if (!hay.includes(kw)) return false;
        }
        return true;
      });
    });

    function openCreate() {
      editingRow.value = null;
      addVisible.value = true;
    }
    function openEdit(row) {
      editingRow.value = row;
      addVisible.value = true;
    }

    async function remove(row) {
      try {
        await ElMessageBox.confirm(`确定删除账号「${row.alias}」？`, "确认", { type: "warning" });
      } catch { return; }
      try {
        await api(`/accounts/${row.id}`, { method: "DELETE" });
        ElMessage.success("已删除");
        await load();
      } catch (e) {
        ElMessage.error(e.message);
      }
    }

    async function openModels(row) {
      modelsAccount.value = row;
      modelsData.value = row.available_models || [];
      modelsDialogVisible.value = true;
    }

    async function refreshModels() {
      const row = modelsAccount.value;
      if (!row) return;
      modelsLoading.value = true;
      try {
        const res = await api(`/accounts/${row.id}/test`, { method: "POST" });
        if (res.ok) {
          modelsData.value = res.models || [];
          ElMessage.success(`已更新，共 ${res.model_count} 个模型`);
          await load();
        } else {
          ElMessage.error(`刷新失败: ${res.stage} - ${res.error || res.status_code}`);
        }
      } catch (e) {
        ElMessage.error(e.message);
      } finally {
        modelsLoading.value = false;
      }
    }

    async function reset(row) {
      try {
        await api(`/accounts/${row.id}/reset`, { method: "POST" });
        ElMessage.success("已重置熔断状态");
        await load();
      } catch (e) {
        ElMessage.error(e.message);
      }
    }

    async function refreshInfo(row) {
      const close = ElMessage({
        message: `正在从 Kiro 拉取「${row.alias}」订阅信息...`,
        type: "info",
        duration: 0,
      });
      try {
        const res = await api(`/accounts/${row.id}/refresh-info`, { method: "POST" });
        close.close();
        if (res.ok) {
          ElMessage.success("订阅信息已更新");
        } else if (res.ban_status === "BANNED") {
          ElNotification.error({
            title: `⛔ ${row.alias} 已被封禁`,
            message: res.ban_reason || res.error || "未知原因",
            duration: 0,
          });
        } else {
          ElMessage.error("刷新失败: " + (res.error || "unknown"));
        }
        await load();
      } catch (e) {
        close.close();
        ElMessage.error(e.message);
      }
    }

    async function toggleEnabled(row) {
      try {
        await api(`/accounts/${row.id}`, { method: "PUT", body: { enabled: !row.enabled } });
        await load();
      } catch (e) {
        ElMessage.error(e.message);
      }
    }

    async function openStats(row) {
      statsAccount.value = row;
      statsData.value = null;
      statsDialogVisible.value = true;
      try {
        statsData.value = await api(`/accounts/${row.id}/stats?days=7`);
        await nextTick();
        renderStatsCharts();
      } catch (e) {
        ElMessage.error(e.message);
      }
    }

    function renderStatsCharts() {
      if (!statsData.value) return;
      const trendEl = document.getElementById("statsTrend");
      if (trendEl) {
        if (statsTrendChart) statsTrendChart.dispose();
        statsTrendChart = echarts.init(trendEl);
        statsTrendChart.setOption({
          tooltip: { trigger: "axis" },
          legend: { data: ["成功", "失败"], top: 0 },
          grid: { left: 40, right: 20, top: 40, bottom: 30 },
          xAxis: { type: "category", data: statsData.value.trend.map((d) => d.date.slice(5)) },
          yAxis: { type: "value" },
          series: [
            { name: "成功", type: "bar", itemStyle: { color: "#16a34a" }, data: statsData.value.trend.map((d) => d.success) },
            { name: "失败", type: "bar", itemStyle: { color: "#dc2626" }, data: statsData.value.trend.map((d) => d.failure) },
          ],
        });
      }
      const modelEl = document.getElementById("statsModels");
      if (modelEl) {
        if (statsModelChart) statsModelChart.dispose();
        statsModelChart = echarts.init(modelEl);
        statsModelChart.setOption({
          tooltip: { trigger: "item" },
          legend: { orient: "vertical", left: "left" },
          series: [
            {
              type: "pie",
              radius: "60%",
              data: statsData.value.models.map((m) => ({ name: m.model, value: m.total })),
            },
          ],
        });
      }
    }

    function accountCardClass(row) {
      if (!row.enabled) return "disabled";
      const s = row.health.status;
      if (s === "broken") return "broken";
      if (s === "cooldown" || s === "recovering") return "cooldown";
      return "";
    }

    onMounted(load);

    return {
      loading, accounts, filteredAccounts, filterKey, searchText,
      addVisible, editingRow,
      statsDialogVisible, statsAccount, statsData,
      modelsDialogVisible, modelsAccount, modelsData, modelsLoading,
      openCreate, openEdit, remove, openModels, refreshModels, reset, toggleEnabled, openStats, refreshInfo,
      accountCardClass,
      fmtTime, fmtRelative, fmtNum, fmtQuotaPct, quotaClass,
      HEALTH_LABEL, TYPE_LABEL, TIER_CONF,
      refresh: load,
    };
  },
  template: `
    <div v-loading="loading">
      <div class="page-header">
        <h1 class="page-title">账号管理</h1>
        <div class="page-actions">
          <el-input v-model="searchText" placeholder="搜索别名 / ID" clearable style="width:220px" size="default" />
          <el-select v-model="filterKey" style="width:130px" size="default">
            <el-option label="全部" value="all" />
            <el-option label="启用中" value="enabled" />
            <el-option label="已禁用" value="disabled" />
            <el-option label="健康" value="healthy" />
            <el-option label="熔断" value="broken" />
          </el-select>
          <el-button @click="refresh">刷新</el-button>
          <el-button type="primary" @click="openCreate">+ 添加账号</el-button>
        </div>
      </div>

      <div v-if="filteredAccounts.length === 0" class="card">
        <div class="empty-tip">
          <div class="icon">📭</div>
          <div v-if="accounts.length === 0">
            尚无账号，点击右上角「+ 添加账号」开始。
          </div>
          <div v-else>没有匹配的账号</div>
        </div>
      </div>

      <div v-else class="account-grid">
        <div v-for="row in filteredAccounts" :key="row.id"
             class="account-card" :class="accountCardClass(row)">
          <div class="account-head">
            <div style="flex:1;min-width:0">
              <div class="account-alias">
                {{ (row.info && row.info.email) || row.alias || row.id.slice(0, 8) }}
              </div>
              <div class="account-id">
                <span>{{ row.id.slice(0, 8) }} · 优先级 {{ row.priority }}</span>
                <span v-if="row.info && row.info.email && row.alias && row.alias !== row.info.email"> · {{ row.alias }}</span>
              </div>
              <div class="account-badges">
                <span class="badge badge-muted">{{ TYPE_LABEL[row.type] || row.type }}</span>
                <span v-if="row.weight && row.weight > 1" class="badge badge-solid">权重 ×{{ row.weight }}</span>
                <span v-if="row.info && row.info.subscription_type && TIER_CONF[row.info.subscription_type]"
                      class="badge" :class="TIER_CONF[row.info.subscription_type].cls">
                  {{ TIER_CONF[row.info.subscription_type].label }}
                </span>
                <span v-if="row.info && row.info.ban_status === 'BANNED'" class="badge badge-banned">已封禁</span>
                <span v-else-if="row.info && row.info.ban_status === 'SUSPENDED'" class="badge badge-suspended">暂停</span>
                <span v-else class="badge badge-dot"
                  :class="{
                    'badge-success': row.health.status === 'healthy',
                    'badge-warning': row.health.status === 'cooldown' || row.health.status === 'recovering',
                    'badge-danger':  row.health.status === 'broken',
                    'badge-muted':   row.health.status === 'disabled',
                  }"
                  :style="(row.health.status === 'cooldown' || row.health.status === 'recovering') ? 'cursor:pointer' : ''"
                  @click="row.health.model_cooldowns && (row._showCooldowns = !row._showCooldowns)">
                  {{ HEALTH_LABEL[row.health.status] || row.health.status }}
                </span>
                <span v-if="!row.enabled" class="badge badge-muted">已禁用</span>
                <span v-if="row.info && row.info.trial_status === 'ACTIVE' && row.info.trial_limit > 0"
                      class="badge badge-tier-trial">试用中</span>
                <span v-if="row.health.failures > 0" class="badge badge-warning">连败 {{ row.health.failures }}</span>
                <div v-if="row._showCooldowns && row.health.model_cooldowns" class="cooldown-models">
                  <div v-for="(cd, model) in row.health.model_cooldowns" :key="model" class="cooldown-model-item">
                    <span class="cooldown-model-name">{{ model }}</span>
                    <span class="cooldown-model-info">连败{{ cd.failures }} · {{ fmtRelative(cd.cooldown_until) }}</span>
                  </div>
                </div>
              </div>
            </div>
            <el-switch :model-value="row.enabled" @change="toggleEnabled(row)" />
          </div>

          <!-- Real Kiro quota (main) -->
          <div v-if="row.info && row.info.usage_limit > 0" class="quota-block">
            <div class="quota-label">
              <span>主配额</span>
              <b>{{ (row.info.usage_current || 0).toFixed(1) }} / {{ row.info.usage_limit.toFixed(0) }}
                 <span class="muted" style="font-weight:normal">({{ fmtQuotaPct(row.info.usage_current, row.info.usage_limit).toFixed(1) }}%)</span></b>
            </div>
            <div class="quota-bar">
              <div class="quota-fill"
                :class="quotaClass(fmtQuotaPct(row.info.usage_current, row.info.usage_limit))"
                :style="{ width: fmtQuotaPct(row.info.usage_current, row.info.usage_limit) + '%' }"></div>
            </div>
          </div>

          <!-- Real Kiro quota (trial) -->
          <div v-if="row.info && row.info.trial_limit > 0" class="quota-block">
            <div class="quota-label">
              <span>试用配额</span>
              <b>{{ (row.info.trial_current || 0).toFixed(1) }} / {{ row.info.trial_limit.toFixed(0) }}</b>
            </div>
            <div class="quota-bar">
              <div class="quota-fill"
                :class="quotaClass(fmtQuotaPct(row.info.trial_current, row.info.trial_limit))"
                :style="{ width: fmtQuotaPct(row.info.trial_current, row.info.trial_limit) + '%' }"></div>
            </div>
          </div>

          <div class="account-stats-row">
            <div class="account-stat">
              <div class="value" :class="{ muted: !row.usage.last_active }">
                {{ row.usage.last_active ? fmtRelative(row.usage.last_active) : '无' }}
              </div>
              <div class="label">最后活跃</div>
            </div>
            <div class="account-stat">
              <div class="value" :class="{ success: row.usage.success_rate >= 95, danger: row.usage.success_rate < 80, muted: !row.usage.success_rate }">
                {{ row.usage.success_rate ? row.usage.success_rate + '%' : '-' }}
              </div>
              <div class="label">成功率</div>
            </div>
            <div class="account-stat">
              <div class="value" :class="{ muted: !row.usage.today_tokens }">
                {{ row.usage.today_tokens ? fmtNum(row.usage.today_tokens) : '-' }}
              </div>
              <div class="label">今日Tokens</div>
            </div>
            <div class="account-stat">
              <div class="value" :class="{ muted: !row.usage.avg_latency_ms }">
                {{ row.usage.avg_latency_ms ? row.usage.avg_latency_ms + 'ms' : '-' }}
              </div>
              <div class="label">均延迟</div>
            </div>
          </div>

          <div class="account-meta-row">
            <div class="kv">Token<b>{{ fmtRelative(row.health.token_expires_at) }}</b></div>
            <div class="kv" v-if="row.info && row.info.next_reset_date">
              重置<b>{{ row.info.next_reset_date }}</b>
            </div>
            <div class="kv" v-if="row.info && row.info.last_refresh_at">
              订阅数据<b>{{ fmtRelative(row.info.last_refresh_at) }}</b>
            </div>
            <div class="kv" v-if="row.health.last_error_at">
              上次错误<b>{{ fmtRelative(row.health.last_error_at) }}</b>
            </div>
            <div class="kv" v-if="row.health.cooldown_until && row.health.status === 'cooldown'">
              冷却<b>{{ fmtRelative(row.health.cooldown_until) }}</b>
            </div>
          </div>

          <div v-if="row.info && row.info.ban_reason" class="muted"
               style="font-size:12px;color:var(--danger);line-height:1.5">
            封禁原因: {{ row.info.ban_reason }}
          </div>

          <div class="account-actions">
            <el-button size="small" @click="openModels(row)">模型</el-button>
            <el-button size="small" type="primary" plain @click="refreshInfo(row)">刷新订阅</el-button>
            <el-button size="small" @click="openStats(row)">统计</el-button>
            <el-button size="small" @click="openEdit(row)">编辑</el-button>
            <el-button v-if="row.health.failures > 0" size="small" type="warning" plain @click="reset(row)">重置</el-button>
            <el-button size="small" type="danger" plain @click="remove(row)">删除</el-button>
          </div>
        </div>
      </div>

      <add-account-dialog
        v-model:visible="addVisible"
        :editing="editingRow"
        @saved="refresh"
      />

      <!-- Stats dialog -->
      <el-dialog v-model="statsDialogVisible"
        :title="(statsAccount && statsAccount.alias) + ' · 7 天统计'" width="800px">
        <div v-if="statsData">
          <div class="stat-grid" style="margin-bottom:16px">
            <div class="stat-card">
              <div class="stat-label">今日成功 / 失败</div>
              <div class="stat-value" style="font-size:20px">
                <span style="color:var(--success)">{{ statsData.summary.today_success }}</span>
                <span class="split">/</span>
                <span class="secondary" style="color:var(--danger)">{{ statsData.summary.today_failure }}</span>
              </div>
            </div>
            <div class="stat-card">
              <div class="stat-label">本月成功 / 失败</div>
              <div class="stat-value" style="font-size:20px">
                <span style="color:var(--success)">{{ statsData.summary.month_success }}</span>
                <span class="split">/</span>
                <span class="secondary" style="color:var(--danger)">{{ statsData.summary.month_failure }}</span>
              </div>
            </div>
            <div class="stat-card">
              <div class="stat-label">平均延迟</div>
              <div class="stat-value" style="font-size:20px">{{ statsData.summary.avg_latency_ms }}ms</div>
            </div>
            <div class="stat-card">
              <div class="stat-label">累计 Tokens</div>
              <div class="stat-value" style="font-size:20px">{{ fmtNum(statsData.summary.total_tokens) }}</div>
            </div>
          </div>
          <div style="font-weight:600;margin:16px 0 8px">每日请求</div>
          <div id="statsTrend" style="width:100%;height:220px"></div>
          <div style="font-weight:600;margin:16px 0 8px">模型分布</div>
          <div id="statsModels" style="width:100%;height:260px"></div>
        </div>
        <div v-else style="text-align:center;padding:40px" v-loading="true"></div>
      </el-dialog>

      <!-- Models dialog -->
      <el-dialog v-model="modelsDialogVisible"
        :title="(modelsAccount && modelsAccount.alias) + ' · 可用模型'" width="500px">
        <div style="margin-bottom:16px;text-align:right">
          <el-button type="primary" size="small" :loading="modelsLoading" @click="refreshModels">
            刷新模型列表
          </el-button>
        </div>
        <div v-if="modelsData && modelsData.length">
          <el-tag v-for="m in modelsData" :key="m" style="margin:0 8px 8px 0" size="default">
            {{ m }}
          </el-tag>
        </div>
        <div v-else style="text-align:center;color:var(--muted);padding:20px">
          暂无模型数据，点击「刷新模型列表」获取
        </div>
      </el-dialog>
    </div>
  `,
};

// ---------------------------------------------------------------------------
// Users (proxy users + api keys)
// ---------------------------------------------------------------------------
const UsersPage = {
  setup() {
    const loading = ref(false);
    const users = ref([]);
    const formVisible = ref(false);
    const editingUser = ref(null);
    const form = reactive({ name: "", notes: "" });
    const newKeyDialog = reactive({ visible: false, apiKey: "", userName: "" });

    const statsDialogVisible = ref(false);
    const statsUser = ref(null);
    const statsData = ref(null);
    const statsLogs = ref([]);
    let statsTrendChart = null;
    let statsModelChart = null;

    async function load() {
      loading.value = true;
      try {
        const res = await api("/users");
        users.value = res.items;
      } catch (e) {
        ElMessage.error(e.message);
      } finally {
        loading.value = false;
      }
    }

    function openCreate() {
      editingUser.value = null;
      form.name = "";
      form.notes = "";
      formVisible.value = true;
    }

    function openEdit(row) {
      editingUser.value = row;
      form.name = row.name;
      form.notes = row.notes || "";
      formVisible.value = true;
    }

    async function save() {
      if (!form.name.trim()) return ElMessage.warning("请填写用户名");
      try {
        if (editingUser.value) {
          await api("/users/" + editingUser.value.id, {
            method: "PUT",
            body: { name: form.name, notes: form.notes },
          });
          ElMessage.success("已更新");
        } else {
          const res = await api("/users", {
            method: "POST",
            body: { name: form.name, notes: form.notes },
          });
          if (res.keys && res.keys.length > 0) {
            newKeyDialog.apiKey = res.keys[0].api_key;
            newKeyDialog.userName = res.name;
            newKeyDialog.visible = true;
          }
        }
        formVisible.value = false;
        await load();
      } catch (e) {
        ElMessage.error(e.message);
      }
    }

    async function toggleEnabled(row) {
      try {
        await api("/users/" + row.id, {
          method: "PUT",
          body: { enabled: !row.enabled },
        });
        await load();
      } catch (e) {
        ElMessage.error(e.message);
        await load();
      }
    }

    async function remove(row) {
      try {
        await ElMessageBox.confirm(
          `确定删除用户「${row.name}」？\n所有关联的 API Key 将立即失效，但历史请求日志会保留。`,
          "确认删除",
          { type: "warning" }
        );
        await api("/users/" + row.id, { method: "DELETE" });
        ElMessage.success("已删除");
        await load();
      } catch (e) {
        if (e?.message) ElMessage.error(e.message);
      }
    }

    async function regenerateKey(row) {
      const key = row.keys && row.keys[0];
      if (!key) return;
      try {
        await ElMessageBox.confirm(
          `重置「${row.name}」的 API Key？\n旧 Key 会立即失效，所有正在使用的客户端必须更换为新 Key。`,
          "确认重置",
          { type: "warning" }
        );
        const res = await api("/keys/" + key.id + "/regenerate", { method: "POST" });
        newKeyDialog.apiKey = res.api_key;
        newKeyDialog.userName = row.name;
        newKeyDialog.visible = true;
        await load();
      } catch (e) {
        if (e?.message) ElMessage.error(e.message);
      }
    }

    async function copyKey(text) {
      try {
        await navigator.clipboard.writeText(text);
        ElMessage.success("已复制到剪贴板");
      } catch {
        ElMessage.warning("复制失败，请手动选择文本");
      }
    }

    async function openStats(row) {
      statsUser.value = row;
      statsData.value = null;
      statsLogs.value = [];
      statsDialogVisible.value = true;
      try {
        const [s, l] = await Promise.all([
          api(`/users/${row.id}/stats?days=7`),
          api(`/users/${row.id}/recent-logs?limit=50`),
        ]);
        statsData.value = s;
        statsLogs.value = l.items || [];
        await nextTick();
        renderStatsCharts();
      } catch (e) {
        ElMessage.error(e.message);
      }
    }

    function renderStatsCharts() {
      if (!statsData.value) return;
      const trendEl = document.getElementById("userStatsTrend");
      if (trendEl) {
        if (statsTrendChart) statsTrendChart.dispose();
        statsTrendChart = echarts.init(trendEl);
        statsTrendChart.setOption({
          tooltip: { trigger: "axis" },
          legend: { data: ["成功", "失败"], top: 0 },
          grid: { left: 40, right: 20, top: 40, bottom: 30 },
          xAxis: { type: "category", data: statsData.value.trend.map((d) => d.date.slice(5)) },
          yAxis: { type: "value" },
          series: [
            { name: "成功", type: "bar", itemStyle: { color: "#16a34a" }, data: statsData.value.trend.map((d) => d.success) },
            { name: "失败", type: "bar", itemStyle: { color: "#dc2626" }, data: statsData.value.trend.map((d) => d.failure) },
          ],
        });
      }
      const modelEl = document.getElementById("userStatsModels");
      if (modelEl) {
        if (statsModelChart) statsModelChart.dispose();
        if (statsData.value.models && statsData.value.models.length) {
          statsModelChart = echarts.init(modelEl);
          statsModelChart.setOption({
            tooltip: { trigger: "item" },
            legend: { orient: "vertical", left: "left" },
            series: [
              {
                type: "pie",
                radius: "60%",
                data: statsData.value.models.map((m) => ({ name: m.model, value: m.total })),
              },
            ],
          });
        }
      }
    }

    function maskKey(k) {
      if (!k) return "";
      if (k.length <= 12) return k;
      return k.slice(0, 6) + "..." + k.slice(-4);
    }

    function fmtRelative(ts) {
      if (!ts) return "—";
      const now = Date.now() / 1000;
      const diff = now - ts;
      if (diff < 60) return Math.max(1, Math.floor(diff)) + " 秒前";
      if (diff < 3600) return Math.floor(diff / 60) + " 分钟前";
      if (diff < 86400) return Math.floor(diff / 3600) + " 小时前";
      return Math.floor(diff / 86400) + " 天前";
    }

    onMounted(load);
    onUnmounted(() => {
      if (statsTrendChart) statsTrendChart.dispose();
      if (statsModelChart) statsModelChart.dispose();
    });

    return {
      loading, users, formVisible, editingUser, form, newKeyDialog,
      statsDialogVisible, statsUser, statsData, statsLogs,
      openCreate, openEdit, save, toggleEnabled, remove, regenerateKey,
      openStats, copyKey, maskKey, fmtRelative, fmtTime, fmtNum, load,
    };
  },
  template: `
    <div v-loading="loading">
      <div class="page-header" style="display:flex;justify-content:space-between;align-items:center">
        <h1 class="page-title">用户管理</h1>
        <el-button type="primary" @click="openCreate">+ 新建用户</el-button>
      </div>

      <div class="card">
        <el-table :data="users" empty-text="暂无用户。点击右上角「新建用户」开始。">
          <el-table-column label="用户" min-width="160">
            <template #default="{ row }">
              <a href="javascript:void(0)" @click="openStats(row)" style="font-weight:600;color:var(--primary);text-decoration:none">{{ row.name }}</a>
              <div class="muted" style="font-size:12px" v-if="row.notes">{{ row.notes }}</div>
            </template>
          </el-table-column>

          <el-table-column label="API Key" min-width="280">
            <template #default="{ row }">
              <div v-if="row.keys && row.keys.length > 0" style="display:flex;gap:6px;align-items:center">
                <code style="font-family:var(--font-mono);font-size:12px" :title="row.keys[0].api_key">
                  {{ maskKey(row.keys[0].api_key) }}
                </code>
                <el-button size="small" link @click="copyKey(row.keys[0].api_key)">复制</el-button>
                <el-tag v-if="!row.keys[0].enabled" size="small" type="info">已禁用</el-tag>
              </div>
              <span v-else class="muted">—</span>
            </template>
          </el-table-column>

          <el-table-column label="状态" width="100">
            <template #default="{ row }">
              <el-switch :model-value="row.enabled" @change="toggleEnabled(row)" />
            </template>
          </el-table-column>

          <el-table-column label="今日" width="80">
            <template #default="{ row }">{{ fmtNum(row.stats.today_requests) }}</template>
          </el-table-column>

          <el-table-column label="今日 Tokens" width="120">
            <template #default="{ row }">{{ fmtNum(row.stats.today_tokens) }}</template>
          </el-table-column>

          <el-table-column label="总请求" width="100">
            <template #default="{ row }">{{ fmtNum(row.stats.total_requests) }}</template>
          </el-table-column>

          <el-table-column label="总 Tokens" width="120">
            <template #default="{ row }">{{ fmtNum(row.stats.total_tokens) }}</template>
          </el-table-column>

          <el-table-column label="最后使用" width="120">
            <template #default="{ row }">{{ fmtRelative(row.stats.last_used_at) }}</template>
          </el-table-column>

          <el-table-column label="操作" width="280" fixed="right">
            <template #default="{ row }">
              <el-button size="small" link @click="openStats(row)">详情</el-button>
              <el-button size="small" link @click="openEdit(row)">编辑</el-button>
              <el-button size="small" link type="warning" @click="regenerateKey(row)">重置 Key</el-button>
              <el-button size="small" link type="danger" @click="remove(row)">删除</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>

      <el-dialog v-model="formVisible"
                 :title="editingUser ? '编辑用户' : '新建用户'"
                 width="480px">
        <el-form label-width="80px">
          <el-form-item label="用户名" required>
            <el-input v-model="form.name" maxlength="64" placeholder="比如：老王、自己、VSCode" />
          </el-form-item>
          <el-form-item label="备注">
            <el-input v-model="form.notes" type="textarea" :rows="2" placeholder="可选" />
          </el-form-item>
        </el-form>
        <template #footer>
          <el-button @click="formVisible = false">取消</el-button>
          <el-button type="primary" @click="save">保存</el-button>
        </template>
      </el-dialog>

      <el-dialog v-model="newKeyDialog.visible" title="API Key 已生成" width="560px" :close-on-click-modal="false">
        <p style="margin-top:0">用户 <strong>{{ newKeyDialog.userName }}</strong> 的 API Key：</p>
        <div style="display:flex;gap:8px;align-items:center">
          <el-input :model-value="newKeyDialog.apiKey" readonly style="font-family:var(--font-mono)" />
          <el-button type="primary" @click="copyKey(newKeyDialog.apiKey)">复制</el-button>
        </div>
        <div class="muted" style="margin-top:12px;font-size:13px">
          请立即复制保存。Key 之后仍然可以在用户列表查看，但建议把它保管在安全的地方。
        </div>
        <template #footer>
          <el-button type="primary" @click="newKeyDialog.visible = false">我已保存</el-button>
        </template>
      </el-dialog>

      <el-dialog v-model="statsDialogVisible"
        :title="(statsUser && statsUser.name) + ' · 7 天统计'" width="900px">
        <div v-if="statsData">
          <div class="stat-grid" style="margin-bottom:16px">
            <div class="stat-card">
              <div class="stat-label">今日成功 / 失败</div>
              <div class="stat-value" style="font-size:20px">
                <span style="color:var(--success)">{{ statsData.summary.today_success }}</span>
                <span class="split">/</span>
                <span class="secondary" style="color:var(--danger)">{{ statsData.summary.today_failure }}</span>
              </div>
            </div>
            <div class="stat-card">
              <div class="stat-label">本月成功 / 失败</div>
              <div class="stat-value" style="font-size:20px">
                <span style="color:var(--success)">{{ statsData.summary.month_success }}</span>
                <span class="split">/</span>
                <span class="secondary" style="color:var(--danger)">{{ statsData.summary.month_failure }}</span>
              </div>
            </div>
            <div class="stat-card">
              <div class="stat-label">平均延迟</div>
              <div class="stat-value" style="font-size:20px">{{ statsData.summary.avg_latency_ms }}ms</div>
            </div>
            <div class="stat-card">
              <div class="stat-label">本月 Tokens</div>
              <div class="stat-value" style="font-size:20px">{{ fmtNum(statsData.summary.month_tokens) }}</div>
            </div>
            <div class="stat-card">
              <div class="stat-label">累计 Tokens</div>
              <div class="stat-value" style="font-size:20px">{{ fmtNum(statsData.summary.total_tokens) }}</div>
            </div>
            <div class="stat-card">
              <div class="stat-label">本月成功率</div>
              <div class="stat-value" style="font-size:20px">{{ statsData.summary.success_rate }}%</div>
            </div>
          </div>

          <div style="font-weight:600;margin:16px 0 8px">每日请求</div>
          <div id="userStatsTrend" style="width:100%;height:220px"></div>

          <div style="font-weight:600;margin:16px 0 8px">模型分布</div>
          <div v-if="statsData.models && statsData.models.length" id="userStatsModels" style="width:100%;height:260px"></div>
          <div v-else class="muted" style="text-align:center;padding:20px">暂无模型调用记录</div>

          <div style="font-weight:600;margin:24px 0 8px">最近 50 次请求</div>
          <el-table :data="statsLogs" empty-text="暂无请求记录" size="small" max-height="320">
            <el-table-column label="时间" width="160">
              <template #default="{ row }">{{ fmtTime(row.ts) }}</template>
            </el-table-column>
            <el-table-column prop="model" label="模型" min-width="140" />
            <el-table-column label="账号" min-width="140">
              <template #default="{ row }">
                <span :title="row.account_email || row.account_id">
                  {{ row.account_email || row.account_alias || '—' }}
                </span>
              </template>
            </el-table-column>
            <el-table-column label="状态" width="80">
              <template #default="{ row }">
                <el-tag v-if="row.status_code && row.status_code < 400" type="success" size="small">{{ row.status_code }}</el-tag>
                <el-tag v-else-if="row.status_code" type="danger" size="small">{{ row.status_code }}</el-tag>
                <el-tag v-else type="info" size="small">—</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="延迟" width="90">
              <template #default="{ row }">{{ row.latency_ms ? row.latency_ms + 'ms' : '—' }}</template>
            </el-table-column>
            <el-table-column label="Tokens" width="90">
              <template #default="{ row }">{{ fmtNum(row.tokens) }}</template>
            </el-table-column>
          </el-table>
        </div>
        <div v-else style="text-align:center;padding:40px" v-loading="true"></div>
      </el-dialog>
    </div>
  `,
};


// ---------------------------------------------------------------------------
// Logs
// ---------------------------------------------------------------------------
const LogsPage = {
  setup() {
    const loading = ref(false);
    const data = ref({ items: [], total: 0, page: 1, page_size: 50 });
    const filters = reactive({ account_id: "", model: "", status: "", user_id: "" });
    const userOptions = ref([]);

    async function loadUsers() {
      try {
        const res = await api("/users");
        userOptions.value = (res.items || []).map((u) => ({
          id: u.id, name: u.name,
        }));
      } catch (e) {
        // Non-fatal: filter just won't be populated
        console.warn("loadUsers failed", e);
      }
    }

    async function load() {
      loading.value = true;
      try {
        const params = new URLSearchParams({
          page: String(data.value.page),
          page_size: String(data.value.page_size),
        });
        if (filters.account_id) params.append("account_id", filters.account_id);
        if (filters.model) params.append("model", filters.model);
        if (filters.status) params.append("status", filters.status);
        if (filters.user_id) params.append("user_id", filters.user_id);
        data.value = await api("/logs?" + params.toString());
      } catch (e) {
        ElMessage.error(e.message);
      } finally {
        loading.value = false;
      }
    }

    function pageChange(p) { data.value.page = p; load(); }
    function resetFilters() {
      filters.account_id = ""; filters.model = ""; filters.status = ""; filters.user_id = "";
      data.value.page = 1; load();
    }

    onMounted(() => { loadUsers(); load(); });
    function rowClassName({ row }) {
      if (row.status_code && row.status_code >= 400) return "row-error";
      return "";
    }
    return { loading, data, filters, userOptions, load, pageChange, resetFilters, fmtTime, fmtNum, rowClassName };
  },
  template: `
    <div v-loading="loading">
      <div class="page-header">
        <h1 class="page-title">请求日志</h1>
      </div>
      <div v-if="data.summary" class="stat-grid" style="margin-bottom:16px">
        <div class="stat-card">
          <div class="stat-label">总请求</div>
          <div class="stat-value">{{ fmtNum(data.summary.total_requests) }}</div>
        </div>
        <div class="stat-card">
          <div class="stat-label">成功率</div>
          <div class="stat-value" :class="{ success: data.summary.success_rate >= 95, danger: data.summary.success_rate < 80 }">
            {{ data.summary.success_rate }}%
          </div>
        </div>
        <div class="stat-card">
          <div class="stat-label">平均延迟</div>
          <div class="stat-value">{{ data.summary.avg_latency_ms }}ms</div>
        </div>
        <div class="stat-card">
          <div class="stat-label">总 Tokens</div>
          <div class="stat-value">{{ fmtNum(data.summary.total_tokens) }}</div>
        </div>
      </div>
      <div class="card" style="margin-bottom:16px">
        <el-form inline>
          <el-form-item label="用户">
            <el-select v-model="filters.user_id" placeholder="全部用户" clearable filterable style="width:180px">
              <el-option v-for="u in userOptions" :key="u.id" :label="u.name" :value="u.id" />
            </el-select>
          </el-form-item>
          <el-form-item label="账号">
            <el-input v-model="filters.account_id" placeholder="account id" clearable style="width:200px" />
          </el-form-item>
          <el-form-item label="模型">
            <el-input v-model="filters.model" placeholder="claude-sonnet-4-5" clearable style="width:200px" />
          </el-form-item>
          <el-form-item label="状态">
            <el-select v-model="filters.status" placeholder="全部" clearable style="width:120px">
              <el-option label="成功" value="success" />
              <el-option label="失败" value="failure" />
            </el-select>
          </el-form-item>
          <el-button type="primary" @click="load">查询</el-button>
          <el-button @click="resetFilters">重置</el-button>
        </el-form>
      </div>

      <div class="card">
        <el-table :data="data.items" size="small" empty-text="无记录" :row-class-name="rowClassName">
          <el-table-column label="时间" width="180">
            <template #default="{ row }">{{ fmtTime(row.ts) }}</template>
          </el-table-column>
          <el-table-column label="用户" width="120" show-overflow-tooltip>
            <template #default="{ row }">
              <span v-if="row.user_name">{{ row.user_name }}</span>
              <span v-else class="muted">—</span>
            </template>
          </el-table-column>
          <el-table-column label="账号" show-overflow-tooltip>
            <template #default="{ row }">
              {{ row.account_email || row.account_alias || row.account_id }}
            </template>
          </el-table-column>
          <el-table-column label="模型" prop="model" show-overflow-tooltip />
          <el-table-column label="API" prop="api_type" width="90" />
          <el-table-column label="状态" width="100">
            <template #default="{ row }">
              <el-tag size="small" :type="row.status_code < 400 ? 'success' : 'danger'">
                {{ row.status_code }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="延迟" width="90">
            <template #default="{ row }">{{ row.latency_ms ? row.latency_ms + 'ms' : '-' }}</template>
          </el-table-column>
          <el-table-column label="Tokens" width="90">
            <template #default="{ row }">{{ row.tokens || '-' }}</template>
          </el-table-column>
          <el-table-column label="错误原因" prop="error_reason" show-overflow-tooltip />
        </el-table>
        <el-pagination
          style="margin-top:16px;justify-content:flex-end"
          :current-page="data.page" :page-size="data.page_size" :total="data.total"
          layout="total, prev, pager, next" @current-change="pageChange"
        />
      </div>
    </div>
  `,
};

// ---------------------------------------------------------------------------
// Settings
// ---------------------------------------------------------------------------
const SettingsPage = {
  emits: ["logout"],
  setup(_, { emit }) {
    const settings = reactive({
      vpn_proxy_url: "",
      log_retention_days: "",
      fake_reasoning_handling: "",
    });
    const pwd = reactive({ current: "", new1: "", new2: "" });

    async function load() {
      try {
        const res = await api("/settings");
        Object.assign(settings, res);
      } catch (e) { ElMessage.error(e.message); }
    }

    async function save() {
      try {
        const body = { settings: {} };
        for (const k of Object.keys(settings)) {
          // Send every field — including empty strings — so clearing
          // an input in the UI actually deletes the DB override and the
          // backend falls back to the .env default.
          body.settings[k] = String(settings[k] ?? "");
        }
        await api("/settings", { method: "PUT", body });
        ElMessage.success("已保存");
        await load();
      } catch (e) { ElMessage.error(e.message); }
    }

    async function changePwd() {
      if (!pwd.current) return ElMessage.warning("请输入当前密码");
      if (pwd.new1.length < 6) return ElMessage.warning("新密码至少 6 位");
      if (pwd.new1 !== pwd.new2) return ElMessage.warning("两次新密码不一致");
      try {
        await api("/change-password", {
          method: "POST", body: { current_password: pwd.current, new_password: pwd.new1 },
        });
        ElMessage.success("密码已修改");
        pwd.current = pwd.new1 = pwd.new2 = "";
      } catch (e) { ElMessage.error(e.message); }
    }

    async function logout() {
      try { await api("/logout", { method: "POST" }); } catch {}
      emit("logout");
    }

    onMounted(load);
    return { settings, pwd, save, changePwd, logout };
  },
  template: `
    <div>
      <div class="page-header">
        <h1 class="page-title">系统设置</h1>
      </div>

      <div class="card" style="margin-bottom:16px">
        <h3 class="card-title">网关设置</h3>
        <el-form label-width="160px">
          <el-form-item label="VPN 代理 URL">
            <el-input v-model="settings.vpn_proxy_url" placeholder="http://127.0.0.1:7890 或 socks5://..." />
          </el-form-item>
          <el-form-item label="日志保留天数">
            <el-input v-model="settings.log_retention_days" placeholder="默认 7" style="max-width:200px" />
          </el-form-item>
          <el-form-item label="Thinking 处理模式">
            <el-select v-model="settings.fake_reasoning_handling" placeholder="使用默认" clearable style="width:240px">
              <el-option label="reasoning_content" value="as_reasoning_content" />
              <el-option label="移除" value="remove" />
              <el-option label="透传" value="pass" />
              <el-option label="仅去标签" value="strip_tags" />
            </el-select>
          </el-form-item>
          <el-button type="primary" @click="save">保存设置</el-button>
        </el-form>
        <div class="muted" style="margin-top:12px">客户端 API Key 已迁移到"用户管理"页，每个用户独立分配。部分配置需重启服务后完全生效。</div>
      </div>

      <div class="card" style="margin-bottom:16px">
        <h3 class="card-title">修改密码</h3>
        <el-form label-width="120px" style="max-width:480px">
          <el-form-item label="当前密码">
            <el-input v-model="pwd.current" type="password" show-password />
          </el-form-item>
          <el-form-item label="新密码">
            <el-input v-model="pwd.new1" type="password" show-password />
          </el-form-item>
          <el-form-item label="确认新密码">
            <el-input v-model="pwd.new2" type="password" show-password />
          </el-form-item>
          <el-button type="primary" @click="changePwd">修改密码</el-button>
        </el-form>
      </div>

      <div class="card">
        <h3 class="card-title">会话</h3>
        <el-button @click="logout">退出登录</el-button>
      </div>
    </div>
  `,
};

// ---------------------------------------------------------------------------
// Root App
// ---------------------------------------------------------------------------
const App = {
  components: { LoginPage, ChangePasswordPage, DashboardPage, AccountsPage, UsersPage, LogsPage, SettingsPage },
  setup() {
    const currentUser = ref(null);
    const currentPage = ref("dashboard");
    const loading = ref(true);

    async function fetchMe() {
      try {
        const me = await api("/me");
        currentUser.value = me;
      } catch (e) {
        currentUser.value = null;
      } finally {
        loading.value = false;
      }
    }

    onMounted(fetchMe);

    function onLogin(res) {
      currentUser.value = {
        username: res.username,
        must_change_password: res.must_change_password,
      };
      currentPage.value = "dashboard";
    }
    function onChangePasswordDone() {
      if (currentUser.value) currentUser.value.must_change_password = false;
    }
    function onLogout() { currentUser.value = null; }

    async function logoutNow() {
      try { await api("/logout", { method: "POST" }); } catch {}
      currentUser.value = null;
    }

    const menu = [
      { key: "dashboard", label: "概览" },
      { key: "accounts", label: "账号" },
      { key: "users", label: "用户" },
      { key: "logs", label: "日志" },
      { key: "settings", label: "设置" },
    ];

    return { currentUser, currentPage, loading, menu, onLogin, onChangePasswordDone, onLogout, logoutNow };
  },
  template: `
    <div v-if="loading" style="display:flex;align-items:center;justify-content:center;height:100%">
      <el-icon class="is-loading" style="font-size:32px"><component :is="'Loading'" /></el-icon>
    </div>
    <login-page v-else-if="!currentUser" @login="onLogin" />
    <change-password-page v-else-if="currentUser.must_change_password" @done="onChangePasswordDone" />

    <div v-else class="app-layout">
      <header class="top-bar">
        <div class="brand">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z" />
          </svg>
          <span>Kiro Gateway</span>
          <span class="version">Admin</span>
        </div>
        <div class="top-right">
          <span class="badge badge-success badge-dot">运行中</span>
          <a href="/docs" target="_blank" class="top-link" title="打开 API 文档（Swagger UI）">
            📖 API 文档
          </a>
          <div class="user-chip" @click="logoutNow" title="点击退出登录">
            <span>👤 {{ currentUser.username }}</span>
            <span style="color:var(--muted);font-size:12px">· 退出</span>
          </div>
        </div>
      </header>

      <main class="main">
        <div class="tabs">
          <div v-for="m in menu" :key="m.key"
               class="tab" :class="{ active: currentPage === m.key }"
               @click="currentPage = m.key">
            {{ m.label }}
          </div>
        </div>

        <dashboard-page v-if="currentPage === 'dashboard'" />
        <accounts-page v-else-if="currentPage === 'accounts'" />
        <users-page v-else-if="currentPage === 'users'" />
        <logs-page v-else-if="currentPage === 'logs'" />
        <settings-page v-else-if="currentPage === 'settings'" @logout="onLogout" />
      </main>
    </div>
  `,
};

const app = createApp(App);
app.use(ElementPlus);
for (const [k, v] of Object.entries(ElementPlusIconsVue || {})) {
  app.component(k, v);
}
app.mount("#app");
