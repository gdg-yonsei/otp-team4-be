package handler

import (
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/gin-gonic/gin"

	"otp-server/internal/config"
)

func TestSessionCookieSameSite(t *testing.T) {
	gin.SetMode(gin.TestMode)
	cases := map[string][]string{
		"lax":  {"SameSite=Lax"},
		"none": {"SameSite=None", "Secure", "Partitioned"},
	}
	for mode, want := range cases {
		h := &Handler{cfg: config.Config{CookieSameSite: mode}}
		w := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(w)
		h.setSessionCookie(c, "w1", "tok", time.Now().Add(time.Hour))
		got := w.Header().Get("Set-Cookie")
		for _, attr := range want {
			if !strings.Contains(got, attr) {
				t.Errorf("%s: Set-Cookie %q missing %q", mode, got, attr)
			}
		}
		if mode == "lax" && strings.Contains(got, "Secure") {
			t.Errorf("lax without COOKIE_SECURE should not be Secure: %q", got)
		}
	}
}
