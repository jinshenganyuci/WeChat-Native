package media

import "mobileprobe/internal/model"

// ConsoleUsage counts live bytes, not reservation sizes. The ref map is for
// joining authorized outbound tasks only and never goes over HTTP.
type ConsoleUsage struct {
	Bytes      int64            `json:"media_bytes"`
	Limit      int64            `json:"media_limit"`
	VideoBytes int64            `json:"video_bytes"`
	VideoLimit int64            `json:"video_limit"`
	Refs       map[string]int64 `json:"-"`
}

func (s *Store) ConsoleUsage(b model.Binding) (ConsoleUsage, error) {
	out := ConsoleUsage{Refs: make(map[string]int64)}
	err := s.transaction(func(rows index) error {
		now := s.now()
		for id, row := range rows {
			if row.Staging || row.Binding != b || !now.Before(row.Expires) || (row.Client != "mac-lab" && row.Client != model.NativeClient) {
				continue
			}
			if row.Kind == "video" {
				out.VideoBytes += row.Offset
			} else {
				out.Bytes += row.Offset
			}
			if row.Published && row.EventID == "" {
				out.Refs[row.Client+"/m_"+id] = row.Bytes
			}
		}
		free, err := s.unreserved(rows)
		// Both rows show the same shared free space plus their recorded use.
		out.Limit, out.VideoLimit = out.Bytes+free, out.VideoBytes+free
		return err
	})
	return out, err
}
