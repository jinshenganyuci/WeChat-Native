package console

import (
	"errors"
	"os"
	"path/filepath"
	"syscall"
	"time"

	"mobileprobe/internal/ledger"
	"mobileprobe/internal/media"
	"mobileprobe/internal/model"
)

const testClient = "mac-lab"

func (h *handler) test(b model.Binding, s session, key string) (ledger.ConsoleTask, error) {
	if !s.AllowTest {
		return ledger.ConsoleTask{}, errDisabled
	}
	key = "console." + key
	a, err := h.api.ByKey(testClient, b, key)
	if errors.Is(err, model.ErrNotFound) {
		if !h.tests.allow(1, 30*time.Second) {
			return ledger.ConsoleTask{}, errRate
		}
		a, _, err = h.api.Submit(testClient, key, model.ActionRequest{
			Binding: b, Action: "send", OfflinePolicy: "reject", Deadline: time.Now().UTC().Add(2 * time.Minute),
			Target:  model.Target{Type: "contact", ID: "filehelper"},
			Content: model.Content{Type: "text", Text: "WeChat Native · 文件传输助手连通性测试"},
		})
	}
	if err != nil {
		return ledger.ConsoleTask{}, err
	}
	if a.Binding != b {
		return ledger.ConsoleTask{}, model.ErrBinding
	}
	return h.task(b, s, a.ActionID, false)
}

func (h *handler) prepareTask(t *ledger.ConsoleTask, s session, usage media.ConsoleUsage) {
	t.CanReconcile = t.CanReconcile && s.AllowReconcile &&
		(t.Client == testClient || (t.Client == model.NativeClient && h.cfg.NativePaired))
	t.MediaBytes = usage.Refs[t.Client+"/"+t.MediaRef]
}

func (h *handler) task(b model.Binding, s session, id string, check bool) (ledger.ConsoleTask, error) {
	if check && !s.AllowReconcile {
		return ledger.ConsoleTask{}, errDisabled
	}
	t, err := h.api.ConsoleTask(b, id)
	if err != nil {
		return ledger.ConsoleTask{}, err
	}
	if check {
		h.prepareTask(&t, s, media.ConsoleUsage{})
		if !t.CanReconcile || t.State != "unknown" || t.ID != id {
			return ledger.ConsoleTask{}, errReconcile
		}
		if !h.checks.allow(10, time.Minute) {
			return ledger.ConsoleTask{}, errRate
		}
		// Use only the owner stored on the original action. Reconcile can
		// enqueue a receipt lookup, never a new permit or a resend.
		if _, err = h.api.Reconcile(t.Client, b, id); err != nil {
			return ledger.ConsoleTask{}, err
		}
		t, err = h.api.ConsoleTask(b, id)
		if err != nil {
			return ledger.ConsoleTask{}, err
		}
	}
	var usage media.ConsoleUsage
	if t.MediaRef != "" {
		usage, err = h.cfg.Media.ConsoleUsage(b)
	}
	h.prepareTask(&t, s, usage)
	return t, err
}

func (h *handler) tasks(b model.Binding, s session, filter string, offset, limit int) (ledger.ConsolePage, error) {
	page, err := h.api.ConsoleTasks(b, filter, offset, limit)
	if err != nil {
		return ledger.ConsolePage{}, err
	}
	var usage media.ConsoleUsage
	for i := range page.Items {
		if page.Items[i].MediaRef != "" && usage.Refs == nil {
			usage, err = h.cfg.Media.ConsoleUsage(b)
			if err != nil {
				return ledger.ConsolePage{}, err
			}
		}
		h.prepareTask(&page.Items[i], s, usage)
	}
	return page, nil
}

type issue struct {
	Code  string `json:"code"`
	Title string `json:"title"`
	Hint  string `json:"hint"`
}

func (h *handler) overview(b model.Binding, s session) (map[string]any, ledger.ConsoleSummary, error) {
	st := h.api.Status()
	if st.Binding != nil && *st.Binding != b {
		return nil, ledger.ConsoleSummary{}, model.ErrBinding
	}
	summary, err := h.api.ConsoleSnapshot(b)
	if err != nil {
		return nil, summary, err
	}
	for i, client := range summary.Clients {
		summary.Clients[i].Paired = client.ID == testClient || h.cfg.NativePaired
	}
	out := map[string]any{
		"version": h.cfg.Version, "adapter_id": st.AdapterID, "wechat_build": st.WeChatBuild,
		"user": 999, "epoch": b.Epoch, "account": ledger.ConsoleMask(b, b.AccountID),
		"allow_test": s.AllowTest, "allow_reconcile": s.AllowReconcile, "expires_at": s.Expires,
		"service": st.Service, "hook": st.Hook, "power_lease": st.PowerLease,
		"checked_at": time.Now().UTC(), "last_probe_at": st.LastProbeAt,
	}
	if st.PowerLease != "registered" {
		out["power_lease"] = "unconfirmed"
	}
	return out, summary, nil
}

func (h *handler) status(b model.Binding, s session, export bool) (map[string]any, error) {
	out, summary, err := h.overview(b, s)
	if err != nil {
		return nil, err
	}
	issues := []issue{}
	if out["hook"] != "ready" {
		issues = append(issues, issue{"wechat_not_ready", "微信暂未应答", "检查分身微信的登录和连接状态，恢复后重新诊断。"})
	} else if out["power_lease"] != "registered" {
		issues = append(issues, issue{"lease_missing", "息屏保护未确认", "检查电源适配模块状态，确认分身微信是否仍在应答。"})
	}
	if summary.Counts["unknown"] > 0 {
		issues = append(issues, issue{"pending_evidence", "有任务等待回执", "打开待确认任务补查原结果，避免重复发送。"})
	}
	if !h.cfg.NativePaired {
		issues = append(issues, issue{"not_paired", "Hermes 未配对", "在手机本机核对 WeChat Native 的客户端证书配置。"})
	}
	out["counts"], out["issues"] = summary.Counts, issues
	out["last_activity_at"], out["last_sent_at"] = summary.LastActivityAt, summary.LastSentAt
	if export {
		// Diagnostic attachments omit individual tasks, identifiers, directory
		// results, session details and credentials, including masked aliases.
		for _, key := range []string{"account", "allow_test", "allow_reconcile", "expires_at"} {
			delete(out, key)
		}
		out["clients"], out["capabilities"] = summary.Clients, h.api.Capabilities()
		out["storage"], err = h.storage(b)
		return out, err
	}
	page, err := h.tasks(b, s, "all", 0, 4)
	out["recent"] = page.Items
	return out, err
}

type storageInfo struct {
	media.ConsoleUsage
	FreeBytes   int64 `json:"free_bytes"`
	LedgerBytes int64 `json:"ledger_bytes"`
}

func (h *handler) storage(b model.Binding) (storageInfo, error) {
	var storage storageInfo
	var disk syscall.Statfs_t
	if err := syscall.Statfs(h.cfg.DataDir, &disk); err != nil {
		return storage, err
	}
	storage.FreeBytes = int64(disk.Bavail) * int64(disk.Bsize)
	for _, name := range []string{"ledger.db", "ledger.db-wal", "ledger.db-shm"} {
		info, err := os.Lstat(filepath.Join(h.cfg.DataDir, name))
		if err == nil && info.Mode().IsRegular() {
			storage.LedgerBytes += info.Size()
		}
	}
	usage, err := h.cfg.Media.ConsoleUsage(b)
	storage.ConsoleUsage = usage
	return storage, err
}

func (h *handler) settings(b model.Binding, s session) (map[string]any, error) {
	out, summary, err := h.overview(b, s)
	if err != nil {
		return nil, err
	}
	out["people_count"], out["clients"] = summary.PeopleCount, summary.Clients
	out["capabilities"] = h.api.Capabilities()
	out["storage"], err = h.storage(b)
	return out, err
}
