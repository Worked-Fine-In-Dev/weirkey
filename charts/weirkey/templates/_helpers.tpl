{{- define "weirkey.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "weirkey.selectorLabels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "weirkey.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{ include "weirkey.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "weirkey.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "weirkey.fullname" .) .Values.serviceAccount.name -}}
{{- else if .Values.serviceAccount.name -}}
{{- .Values.serviceAccount.name -}}
{{- else if .Values.rbac.create -}}
{{- fail "serviceAccount.name is required when serviceAccount.create=false and rbac.create=true; binding executor permissions to the namespace's default service account would give them to every pod that uses it" -}}
{{- else -}}
default
{{- end -}}
{{- end -}}

{{- define "weirkey.secretName" -}}
{{- default (include "weirkey.fullname" .) .Values.existingSecret -}}
{{- end -}}

{{/*
The release revision in which the chart-managed secrets last changed: kept from the running
Deployment while the Secret's data is unchanged, else the current revision.
*/}}
{{- define "weirkey.secretsVersion" -}}
{{- $name := include "weirkey.fullname" . -}}
{{- $want := dict -}}
{{- range $key, $value := .Values.secrets -}}
{{- if $value -}}{{- $_ := set $want $key (toString $value | b64enc) -}}{{- end -}}
{{- end -}}
{{- $secret := lookup "v1" "Secret" .Release.Namespace $name -}}
{{- $deployment := lookup "apps/v1" "Deployment" .Release.Namespace $name -}}
{{- $previous := "" -}}
{{- if $deployment -}}
{{- $previous = index ($deployment.spec.template.metadata.annotations | default dict) "weirkey.dev/secrets-version" | default "" -}}
{{- end -}}
{{- if and $secret $previous (eq (toJson ($secret.data | default dict)) (toJson $want)) -}}
{{- $previous -}}
{{- else -}}
{{- .Release.Revision -}}
{{- end -}}
{{- end }}

{{- define "weirkey.accessNamespace" -}}
{{- /* `dig` keeps `helm upgrade --reuse-values` from 0.1.1, whose values lack accessNamespace. */ -}}
{{- dig "name" "" (.Values.rbac.accessNamespace | default dict) | default (printf "%s-access" .Release.Namespace | trunc 63 | trimSuffix "-") -}}
{{- end -}}

{{- define "weirkey.image" -}}
{{- if .digest -}}
{{- printf "%s@%s" .repository .digest -}}
{{- else -}}
{{- printf "%s:%s" .repository .tag -}}
{{- end -}}
{{- end -}}
