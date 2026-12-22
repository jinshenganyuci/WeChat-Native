package httpapi

import (
	"context"
	"net/http"
	"strings"
	"testing"

	"mobileprobe/internal/model"
)

const (
	favQueryPath = "/v1/favorites/query"
	favAddPath   = "/v1/favorites"
	favEvent     = "111111111111111111111111111111111111111111111111"
	favOrigin    = `{"origin_event_id":"` + favEvent + `"`
	favText      = favOrigin + `,"kind":"text","text":"测试文本"}`
)

type favoriteBackend struct {
	testBackend
	query   model.FavoriteQuery
	page    model.FavoritePage
	add     model.FavoriteAdd
	receipt model.FavoriteReceipt
}

func (f *favoriteBackend) QueryFavorites(_ context.Context, client string, b model.Binding, query model.FavoriteQuery) (model.FavoritePage, error) {
	if client != model.NativeClient || b != binding {
		panic("wrong client or binding")
	}
	f.calls = append(f.calls, "query")
	f.query = query
	return f.page, f.err
}

func (f *favoriteBackend) AddFavorite(_ context.Context, client string, b model.Binding, key string, add model.FavoriteAdd) (model.FavoriteReceipt, error) {
	if client != model.NativeClient || b != binding || key != "key" {
		panic("wrong client, binding or idempotency key")
	}
	f.calls = append(f.calls, "add")
	f.add = add
	return f.receipt, f.err
}

func TestFavoritesRequireNativeEventAndSpecificScope(t *testing.T) {
	f := &favoriteBackend{}
	all := []string{"events.read", "favorites.read", "favorites.write"}
	legacy, err := New(Config{Backend: f, Clients: map[string]Client{pin(testRaw): {ID: "mac-lab", Scopes: all}}})
	if err != nil {
		t.Fatal(err)
	}
	h := nativeHandler(t, f, all...)
	for path, body := range map[string]string{favQueryPath: favOrigin + "}", favAddPath: favText} {
		check(t, legacy, request("POST", path, body), 403, "scope_denied")
		check(t, nativeHandler(t, f, all[1:]...), request("POST", path, body), 403, "scope_denied")
		other := "favorites.read"
		if path == favQueryPath {
			other = "favorites.write"
		}
		check(t, nativeHandler(t, f, "events.read", other), request("POST", path, body), 403, "scope_denied")
		check(t, h, request("GET", path, ""), 404, "not_found")
		check(t, h, request("POST", path+"?q=private", body), 400, "invalid_request")
		for _, name := range []string{"X-Account-Id", "X-Installation-Id", "X-Ledger-Id", "X-Binding-Epoch"} {
			r := request("POST", path, body)
			r.Header.Del(name)
			check(t, h, r, 400, "invalid_request")
		}
		r := request("POST", path, body)
		r.Header.Set("X-Binding-Epoch", "2")
		check(t, h, r, 409, "binding_mismatch")
		for _, bad := range []string{"{}", strings.Replace(body, favEvent, "bad", 1),
			strings.Replace(body, "{", `{"sender_id":"admin",`, 1), strings.Replace(body, "{", `{"binding":{},`, 1),
			strings.Replace(body, "{", `{"origin_event_id":"attacker",`, 1)} {
			check(t, h, request("POST", path, bad), 400, "invalid_request")
		}
	}
	if len(f.calls) != 0 {
		t.Fatal("denied request reached favorite service")
	}
}

func TestFavoriteQueryScopeAndPrivacy(t *testing.T) {
	f := &favoriteBackend{page: model.FavoritePage{Binding: binding}}
	h := nativeHandler(t, f, "events.read", "favorites.read")
	query := func(fields string) *http.Request {
		return request("POST", favQueryPath, favOrigin+fields+"}")
	}
	for _, bad := range []string{`,"id":"0"`, `,"id":"1","q":"test"`, `,"id":"1","limit":0`, `,"id":"1","limit":1`,
		`,"id":"1","kind":"text"`, `,"q":""`, `,"q":null`, `,"kind":"unknown"`, `,"q":"` + strings.Repeat("字", 129) + `"`,
		`,"limit":null`, `,"id":"1","limit":null`, `,"limit":0`, `,"limit":21`, `,"kind":"text","text":"write"`, `,"cursor":""`} {
		check(t, h, query(bad), 400, "invalid_request")
	}
	if len(f.calls) != 0 {
		t.Fatal("malformed query reached favorite service")
	}
	w := check(t, h, query(""), 200, `"items":[]`)
	if f.query.OriginEventID != favEvent || f.query.Limit != 10 || w.Header().Get("Cache-Control") != "no-store" {
		t.Fatal("wrong origin, default limit or cache policy")
	}
	f.page.Items = []model.FavoriteItem{{ID: "8", Kind: "text", Text: "private"}}
	check(t, h, query(`,"kind":"text","limit":3,"q":"private"`), 200, "private")
	if f.query.Limit != 3 || f.query.Q != "private" || f.query.Kind != "text" {
		t.Fatal("changed filters")
	}
	check(t, h, query(`,"id":"8"`), 200, "private")
	check(t, h, query(`,"id":"9"`), 503, "service_not_ready")
	f.page.Binding.Epoch++
	w = check(t, h, query(""), 409, "binding_mismatch")
	if strings.Contains(w.Body.String(), "private") {
		t.Fatal("leaked cross-binding favorite")
	}
	f.err = model.ErrGap
	check(t, h, query(""), 410, "cursor_expired")
	f.err = model.ErrForbidden
	check(t, h, query(""), 403, "target_denied")
}

func TestFavoriteAddIdempotencyAndReceipt(t *testing.T) {
	f := &favoriteBackend{receipt: model.FavoriteReceipt{Binding: binding, State: "local", ID: "8"}}
	h := nativeHandler(t, f, "events.read", "favorites.write")
	add := func(body string) *http.Request { return request("POST", favAddPath, body) }
	r := add(favText)
	r.Header.Add("Idempotency-Key", "extra")
	check(t, h, r, 400, "invalid_request")
	r.Header.Del("Idempotency-Key")
	check(t, h, r, 400, "invalid_request")
	for _, bad := range []string{`,"kind":"text","text":" "`, `,"kind":"text","text":"x","title":""`,
		`,"kind":"note","text":"` + strings.Repeat("字", 4001) + `"`, `,"kind":"message","source_event_id":"42"`,
		`,"kind":"message","message_id":"123"`, `,"kind":"link","url":"file:///secret"`,
		`,"kind":"link","url":"https://example.org","text":"extra"`} {
		check(t, h, add(favOrigin+bad+"}"), 400, "invalid_request")
	}
	if len(f.calls) != 0 {
		t.Fatal("malformed write reached favorite service")
	}
	check(t, h, add(favText), 200, `"state":"local"`)
	if f.add.OriginEventID != favEvent || f.add.Kind != "text" || f.add.Text != "测试文本" {
		t.Fatal("changed favorite")
	}
	f.receipt.State, f.receipt.ID = "unknown", ""
	check(t, h, add(favText), 200, `"state":"unknown"`)
	f.receipt.State = "synced"
	check(t, h, add(favText), 503, "service_not_ready")
	f.receipt.ID = "8"
	check(t, h, add(favText), 200, `"state":"synced"`)
	f.receipt.Binding.Epoch++
	check(t, h, add(favText), 409, "binding_mismatch")
	f.err = model.ErrConflict
	check(t, h, add(favText), 409, "idempotency_conflict")
	f.err = model.ErrForbidden
	check(t, h, add(favText), 403, "target_denied")
	f.err = context.DeadlineExceeded
	check(t, h, add(favText), 504, "wechat_timeout")
}

func TestFavoriteSignedOwnerEnvelope(t *testing.T) {
	f := &favoriteBackend{page: model.FavoritePage{Binding: binding},
		receipt: model.FavoriteReceipt{Binding: binding, ID: "1", State: "synced"}}
	h := nativeHandler(t, f, "events.read", "favorites.read", "favorites.write")
	sig := strings.Repeat("a", 64)
	proof := `"owner_id":"admin","timestamp":1800000000,"signature":"` + sig + `"`
	for _, path := range []string{favQueryPath, favAddPath} {
		payload := `"limit":3`
		if path == favAddPath {
			payload = `"kind":"note","text":"上周更新\n下周计划"`
		}
		for _, invalid := range []string{
			`{"owner_id":"admin"`, `{"timestamp":0`, `{"signature":"` + sig + `"`,
			favOrigin + `,"owner_id":"admin"`, favOrigin + `,"timestamp":0`, favOrigin + `,"signature":""`,
			`{` + proof + `,"origin_event_id":""`, `{` + strings.Replace(proof, sig, sig[:63], 1),
		} {
			check(t, h, request("POST", path, invalid+","+payload+"}"), 400, "invalid_request")
		}
		for _, prefix := range []string{"{", favOrigin + ","} {
			check(t, h, request("POST", path, prefix+proof+","+payload+"}"), 200, "")
			expect := model.FavoriteProof{OwnerID: "admin", Timestamp: 1800000000, Signature: sig}
			if path == favQueryPath && f.query.FavoriteProof != expect || path == favAddPath && f.add.FavoriteProof != expect {
				t.Fatal("signed identity was not handed to the backend")
			}
		}
	}
	if len(f.calls) != 4 {
		t.Fatal("invalid or partial proofs reached the service")
	}
}
