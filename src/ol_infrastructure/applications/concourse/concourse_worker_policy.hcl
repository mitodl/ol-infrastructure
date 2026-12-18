# The worker's TSA key pair, which its Vault agent renders.
path "secret-concourse/data/worker" {
  capabilities = ["read"]
}
