# Run from deploy/gcp/bake after `terraform apply`. See docs/cloud-bake.md.
#   make up | down | status | ssh | log
#   make atlas ARGS="doctor"                  one argus-atlas command on the VM
#   make bake SCRIPT=my-bake.sh && make tail  a script of commands, in tmux; re-run it after a preemption
#   make pull DEST=./jobs                     copy the finished jobs home
#   make publish [SRC=antique] [PREFIX=..]    copy finished jobs to R2 (needs publish_r2; copy only)
#                                           omit SRC to copy every job
VM     := atlas-bake
ZONE   := $(shell terraform output -raw zone 2>/dev/null)
BUCKET := $(shell terraform output -raw data_bucket 2>/dev/null)
SSH    := gcloud compute ssh $(VM) --zone $(ZONE) --tunnel-through-iap

up:
	gcloud compute instances start $(VM) --zone $(ZONE)
down:
	gcloud compute instances stop $(VM) --zone $(ZONE)
status:
	gcloud compute instances describe $(VM) --zone $(ZONE) --format='value(status,lastStartTimestamp,lastStopTimestamp)'
ssh:
	$(SSH)
log:
	$(SSH) --command 'sudo tail -n 40 /var/log/atlas-bake-startup.log'

atlas:
	$(SSH) --command 'sudo -iu atlas atlas $(ARGS)'

# Staged in your own home on the VM, not in /tmp, where another user could swap it before the install.
bake:
	@test -n "$(SCRIPT)" || { echo 'usage: make bake SCRIPT=path/to/bake.sh'; exit 1; }
	gcloud compute scp $(SCRIPT) $(VM):atlas-bake.sh --zone $(ZONE) --tunnel-through-iap
	$(SSH) --command 'sudo install -o atlas -m 755 "$$HOME/atlas-bake.sh" /home/atlas/bake.sh && sudo -iu atlas tmux new -d -s bake "bash ~/bake.sh 2>&1 | tee -a ~/bake.log"'
tail:
	$(SSH) --command 'sudo tail -f /home/atlas/bake.log'

pull:
	@test -n "$(DEST)" || { echo 'usage: make pull DEST=./jobs'; exit 1; }
	gcloud storage rsync -r gs://$(BUCKET)/atlas/jobs $(DEST)

publish:
	$(SSH) --command 'sudo -iu atlas atlas-publish "$(SRC)" "$(PREFIX)"'

.PHONY: up down status ssh log atlas bake tail pull publish
