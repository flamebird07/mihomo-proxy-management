package main

import (
	"encoding/json"
	"encoding/pem"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
)

type fixture struct {
	URL         string
	Certificate string
}

func server(major int) (*httptest.Server, fixture) {
	test := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodHead || r.ProtoMajor != major {
			w.WriteHeader(http.StatusHTTPVersionNotSupported)
			return
		}
		w.WriteHeader(http.StatusOK)
	}))
	test.EnableHTTP2 = major == 2
	test.StartTLS()
	certificate := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: test.Certificate().Raw})
	return test, fixture{URL: test.URL, Certificate: string(certificate)}
}

func main() {
	h1, one := server(1)
	defer h1.Close()
	h2, two := server(2)
	defer h2.Close()
	output, err := json.Marshal(map[string]fixture{"http1": one, "http2": two})
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	fmt.Println(string(output))
	select {}
}
