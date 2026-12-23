// ekn-celoracle answers what Kubernetes' own CEL does, for the tests of
// `ekn.schemacel`. It is not in ekn's closure.
//
//	ekn-celoracle dump 34 35 36 37   every function overload and macro, per minor version
//	ekn-celoracle eval <cases.json   the value or the error of each case
//	ekn-celoracle lines              the same, one case and one result per line
package main

import (
	"bufio"
	"context"
	"encoding/base64"
	gojson "encoding/json"
	"fmt"
	"io"
	"os"
	"slices"
	"sort"
	"strconv"
	"strings"

	"github.com/google/cel-go/cel"
	"github.com/google/cel-go/common/types"
	"github.com/google/cel-go/common/types/ref"
	"github.com/google/cel-go/common/types/traits"
	"k8s.io/apiextensions-apiserver/pkg/apis/apiextensions"
	apiv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	"k8s.io/apiextensions-apiserver/pkg/apiserver/schema"
	schemacel "k8s.io/apiextensions-apiserver/pkg/apiserver/schema/cel"
	"k8s.io/apiextensions-apiserver/pkg/apiserver/schema/defaulting"
	"k8s.io/apimachinery/pkg/api/resource"
	"k8s.io/apimachinery/pkg/util/json"
	"k8s.io/apimachinery/pkg/util/version"
	celconfig "k8s.io/apiserver/pkg/apis/cel"
	apiservercel "k8s.io/apiserver/pkg/cel"
	"k8s.io/apiserver/pkg/cel/environment"
)

type overload struct {
	ID     string   `json:"id"`
	Args   []string `json:"args"`
	Result string   `json:"result"`
	Member bool     `json:"member"`
}

type environ struct {
	Functions map[string][]overload `json:"functions"`
	Macros    []string              `json:"macros"`
}

// Case is an expression over `self`, or an object with its CRD schema.
type Case struct {
	Expression string `json:"expression,omitempty"`
	Minor      uint   `json:"minor,omitempty"`
	// Unchecked evaluates without the type checker, as celpy does. Kubernetes never does.
	Unchecked bool           `json:"unchecked,omitempty"`
	Self      any            `json:"self,omitempty"`
	Schema    map[string]any `json:"schema,omitempty"`
	Object    any            `json:"object,omitempty"`
	// Root marks Schema as a whole custom resource's.
	Root bool `json:"root,omitempty"`
}

type value struct {
	Type  string `json:"type"`
	Value any    `json:"value"`
}

type failure struct {
	Path    string `json:"path"`
	Message string `json:"message"`
}

type result struct {
	// Outcome is value, error, syntax, compile or panic for an expression, checked for an object.
	// The parser refuses a syntax case and the type checker a compile case.
	Outcome string `json:"outcome"`
	Value   *value `json:"value,omitempty"`
	Message string `json:"message,omitempty"`
	// Overloads the type checker resolved a call to with no other candidate.
	Overloads []string  `json:"overloads,omitempty"`
	Macros    []string  `json:"macros,omitempty"`
	Failures  []failure `json:"failures,omitempty"`
}

func env(minor uint) *cel.Env {
	e, err := environment.MustBaseEnvSet(version.MajorMinor(1, minor)).Env(environment.NewExpressions)
	must(err)
	e, err = e.Extend(cel.Variable("self", cel.DynType), cel.EnableMacroCallTracking())
	must(err)
	return e
}

func must(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, "ekn-celoracle:", err)
		os.Exit(1)
	}
}

func dump(minors []string) map[string]environ {
	out := map[string]environ{}
	for _, text := range minors {
		minor, err := strconv.ParseUint(text, 10, 32)
		must(err)
		e, err := environment.MustBaseEnvSet(version.MajorMinor(1, uint(minor))).Env(environment.NewExpressions)
		must(err)
		d := environ{Functions: map[string][]overload{}, Macros: []string{}}
		for name, fn := range e.Functions() {
			for _, o := range fn.OverloadDecls() {
				args := []string{}
				for _, a := range o.ArgTypes() {
					args = append(args, a.String())
				}
				d.Functions[name] = append(d.Functions[name], overload{o.ID(), args, o.ResultType().String(), o.IsMemberFunction()})
			}
			sort.Slice(d.Functions[name], func(i, j int) bool { return d.Functions[name][i].ID < d.Functions[name][j].ID })
		}
		for _, m := range e.Macros() {
			d.Macros = append(d.Macros, m.MacroKey())
		}
		sort.Strings(d.Macros)
		out["1."+text] = d
	}
	return out
}

// decimal writes a quantity as a number, however Go holds it.
func decimal(q *resource.Quantity) string {
	number := q.DeepCopy()
	text := number.AsDec().String()
	if strings.Contains(text, ".") {
		text = strings.TrimRight(strings.TrimRight(text, "0"), ".")
	}
	return text
}

// encode writes a value with its CEL type. An integer and a double are
// strings, because JSON readers disagree on their range.
func encode(v ref.Val) *value {
	switch t := v.(type) {
	case types.Bool:
		return &value{"bool", bool(t)}
	case types.Int:
		return &value{"int", strconv.FormatInt(int64(t), 10)}
	case types.Uint:
		return &value{"uint", strconv.FormatUint(uint64(t), 10)}
	case types.Double:
		return &value{"double", strconv.FormatFloat(float64(t), 'g', -1, 64)}
	case types.String:
		return &value{"string", string(t)}
	case types.Bytes:
		return &value{"bytes", base64.StdEncoding.EncodeToString(t)}
	case types.Null:
		return &value{"null", nil}
	case types.Duration:
		return &value{"duration", strconv.FormatInt(int64(t.Duration), 10)}
	case types.Timestamp:
		return &value{"timestamp", t.Time.UTC().Format("2006-01-02T15:04:05.000000000Z")}
	case *types.Optional:
		if !t.HasValue() {
			return &value{"optional", nil}
		}
		return &value{"optional", encode(t.GetValue())}
	case *types.Type:
		return &value{"type", t.TypeName()}
	case apiservercel.Quantity:
		return &value{"quantity", decimal(t.Quantity)}
	case *apiservercel.Quantity:
		return &value{"quantity", decimal(t.Quantity)}
	case apiservercel.URL:
		return &value{"url", t.URL.String()}
	case apiservercel.IP:
		return &value{"ip", t.Addr.String()}
	case apiservercel.CIDR:
		return &value{"cidr", t.Prefix.String()}
	case apiservercel.Semver:
		return &value{"semver", t.Version.String()}
	case *apiservercel.Format:
		return &value{"format", t.Name}
	case apiservercel.Format:
		return &value{"format", t.Name}
	case traits.Lister:
		out := []*value{}
		for it := t.Iterator(); it.HasNext() == types.True; {
			out = append(out, encode(it.Next()))
		}
		return &value{"list", out}
	case traits.Mapper:
		out := [][2]*value{}
		for it := t.Iterator(); it.HasNext() == types.True; {
			key := it.Next()
			out = append(out, [2]*value{encode(key), encode(t.Get(key))})
		}
		slices.SortFunc(out, func(a, b [2]*value) int {
			x, y := fmt.Sprint(a[0].Type, a[0].Value), fmt.Sprint(b[0].Type, b[0].Value)
			if x < y {
				return -1
			}
			return 1
		})
		return &value{"map", out}
	}
	return &value{v.Type().TypeName(), fmt.Sprint(v.Value())}
}

func expression(c Case, envs map[uint]*cel.Env) (r result) {
	// cel-go v0.29.2's checker indexes an empty list on `'%s'.format([])`.
	defer func() {
		if cause := recover(); cause != nil {
			r = result{Outcome: "panic", Message: fmt.Sprint(cause)}
		}
	}()
	e, ok := envs[c.Minor]
	if !ok {
		e = env(c.Minor)
		envs[c.Minor] = e
	}
	parsed, issues := e.Parse(c.Expression)
	if issues.Err() != nil {
		return result{Outcome: "syntax", Message: issues.Err().Error()}
	}
	if c.Unchecked {
		evaluate(e, parsed, c.Self, &r)
		return r
	}
	ast, issues := e.Check(parsed)
	if issues.Err() != nil {
		return result{Outcome: "compile", Message: issues.Err().Error()}
	}
	checked, err := cel.AstToCheckedExpr(ast)
	must(err)
	for _, reference := range checked.GetReferenceMap() {
		if ids := reference.GetOverloadId(); len(ids) == 1 && !slices.Contains(r.Overloads, ids[0]) {
			r.Overloads = append(r.Overloads, ids[0])
		}
	}
	sort.Strings(r.Overloads)
	for _, call := range checked.GetSourceInfo().GetMacroCalls() {
		key := fmt.Sprintf("%s:%d:%t", call.GetCallExpr().GetFunction(), len(call.GetCallExpr().GetArgs()), call.GetCallExpr().GetTarget() != nil)
		if !slices.Contains(r.Macros, key) {
			r.Macros = append(r.Macros, key)
		}
	}
	sort.Strings(r.Macros)
	evaluate(e, ast, c.Self, &r)
	return r
}

func evaluate(e *cel.Env, ast *cel.Ast, self any, r *result) {
	program, err := e.Program(ast)
	if err != nil {
		r.Outcome, r.Message = "error", err.Error()
		return
	}
	v, _, err := program.Eval(map[string]any{"self": self})
	if err != nil {
		r.Outcome, r.Message = "error", err.Error()
		return
	}
	r.Outcome, r.Value = "value", encode(v)
}

func object(c Case) result {
	raw, err := gojson.Marshal(c.Schema)
	must(err)
	var external apiv1.JSONSchemaProps
	must(json.Unmarshal(raw, &external))
	var internal apiextensions.JSONSchemaProps
	must(apiv1.Convert_v1_JSONSchemaProps_To_apiextensions_JSONSchemaProps(&external, &internal, nil))
	s, err := schema.NewStructural(&internal)
	if err != nil {
		return result{Outcome: "compile", Message: err.Error()}
	}
	// The API server decodes in this order.
	defaulting.PruneNonNullableNullsWithoutDefaults(c.Object, s)
	defaulting.Default(c.Object, s)
	r := result{Outcome: "checked"}
	errs, _ := schemacel.NewValidator(s, c.Root, celconfig.PerCallLimit).
		Validate(context.Background(), nil, s, c.Object, nil, celconfig.RuntimeCELCostBudget)
	for _, e := range errs {
		r.Failures = append(r.Failures, failure{e.Field, e.Detail})
	}
	return r
}

// lines answers each case before it reads the next one, for a caller that
// chooses a case from the last answer.
func lines() {
	reader := bufio.NewReader(os.Stdin)
	encoder := gojson.NewEncoder(os.Stdout)
	encoder.SetEscapeHTML(false)
	envs := map[uint]*cel.Env{}
	for {
		line, err := reader.ReadBytes('\n')
		if err == io.EOF {
			return
		}
		must(err)
		var c Case
		must(json.Unmarshal(line, &c))
		must(encoder.Encode(expression(c, envs)))
	}
}

func main() {
	if len(os.Args) < 2 {
		must(fmt.Errorf("usage: ekn-celoracle dump MINOR... | eval | lines"))
	}
	var out any
	switch os.Args[1] {
	case "lines":
		lines()
		return
	case "dump":
		out = dump(os.Args[2:])
	case "eval":
		raw, err := io.ReadAll(os.Stdin)
		must(err)
		// apimachinery's decoder: encoding/json makes every integer a
		// float64, which a schema of type integer refuses.
		var cases []Case
		must(json.Unmarshal(raw, &cases))
		var generic []map[string]any
		must(json.Unmarshal(raw, &generic))
		envs := map[uint]*cel.Env{}
		results := []result{}
		for i, c := range cases {
			c.Self, c.Object = generic[i]["self"], generic[i]["object"]
			if c.Schema != nil {
				results = append(results, object(c))
			} else {
				results = append(results, expression(c, envs))
			}
		}
		out = results
	default:
		must(fmt.Errorf("unknown command %q", os.Args[1]))
	}
	encoder := gojson.NewEncoder(os.Stdout)
	encoder.SetEscapeHTML(false)
	must(encoder.Encode(out))
}
