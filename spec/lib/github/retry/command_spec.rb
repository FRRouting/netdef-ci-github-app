#  SPDX-License-Identifier: BSD-2-Clause
#
#  retry_spec.rb
#  Part of NetDEF CI System
#
#  Copyright (c) 2023 by
#  Network Device Education Foundation, Inc. ("NetDEF")
#
#  frozen_string_literal: true

describe Github::Retry::Command do
  let(:github_retry) { described_class.new(payload) }
  let(:fake_unavailable) { Github::Build::UnavailableJobs.new(nil) }

  before do
    # The retry queues the detection of jobs without webhook, which runs inline here: no Bamboo Specs.
    allow(BambooCi::PlanSpecs).to receive(:jobs).and_return(nil)
    allow(File).to receive(:read).and_return('')
    allow(OpenSSL::PKey::RSA).to receive(:new).and_return(OpenSSL::PKey::RSA.new(2048))
    allow(Github::Build::UnavailableJobs).to receive(:new).and_return(fake_unavailable)
  end

  context 'when receives an empty payload' do
    let(:payload) { {} }

    it 'must returns error' do
      expect(github_retry.start).to eq([422, 'Payload can not be blank'])
    end
  end

  describe 'Validates different Ci Job status' do
    let(:payload) do
      {
        'check_run' => {
          'id' => stage.check_ref
        }
      }
    end

    context 'when Ci Job is queued' do
      let(:stage) { create(:stage) }
      let(:ci_job) { create(:ci_job, stage: stage) }

      it 'must returns not modified' do
        expect(github_retry.start).to eq([406, 'Already enqueued this execution'])
      end
    end

    context 'when Ci Job is in_progress' do
      let(:stage) { create(:stage, :in_progress) }
      let(:ci_job) { create(:ci_job, status: 'in_progress') }

      it 'must returns not modified' do
        expect(github_retry.start).to eq([406, 'Already enqueued this execution'])
      end
    end

    context 'when Ci Job is failure' do
      let(:configuration) { create(:stage_configuration) }
      let(:check_suite) { create(:check_suite) }
      let(:ci_job) { create(:ci_job, check_suite: check_suite, status: 'failure', stage: ci_job_build_stage) }
      let(:fake_client) { Octokit::Client.new }
      let(:fake_github_check) { Github::Check.new(nil) }
      let(:stage) { create(:stage, check_suite: check_suite, status: 'failure', configuration: configuration) }
      let(:ci_job_checkout_code) do
        create(:ci_job, check_suite: check_suite, status: 'failure', stage: stage)
      end
      let(:payload) do
        {
          'check_run' => {
            'id' => ci_job_build_stage.check_ref
          },
          'sender' => {
            'login' => 'test',
            'id' => 1,
            'type' => 'user'
          }
        }
      end
      let(:ci_job_build_stage) do
        create(:stage,
               check_suite: check_suite, status: 'failure',
               configuration: configuration, name: configuration.github_check_run_name)
      end

      before do
        ci_job
        ci_job_checkout_code

        allow(Octokit::Client).to receive(:new).and_return(fake_client)
        allow(fake_client).to receive(:find_app_installations).and_return([{ 'id' => 1 }])
        allow(fake_client).to receive(:create_app_installation_access_token).and_return({ 'token' => 1 })

        allow(Github::Check).to receive(:new).and_return(fake_github_check)
        allow(fake_github_check).to receive(:create).and_return(ci_job.check_suite)
        allow(fake_github_check).to receive(:queued)
        allow(fake_github_check).to receive(:fetch_username).and_return({})

        allow(BambooCi::StopPlan).to receive(:build)
        allow(BambooCi::Result).to receive(:active?).and_return(true)
        allow(BambooCi::Retry).to receive(:restart).and_return(Net::HTTPOK.new('1.1', '200', 'OK'))

        allow(BambooCi::RunningPlan).to receive(:fetch).and_return([])

        ci_job_checkout_code
        ci_job_build_stage
      end

      it 'must returns success' do
        expect(github_retry.start).to eq([200, 'Retrying failure jobs'])
        expect(ci_job.reload.status).to eq('queued')
      end

      it 'must create audit retry' do
        github_retry.start
        expect(AuditRetry.count).to eq(1)
        expect(AuditRetry.first.github_username).to eq('test')
      end

      it 'must still have its previous status' do
        expect(ci_job_checkout_code.reload.status).to eq('failure')
      end

      context 'when Bamboo fails while restarting the plan' do
        before do
          allow(BambooCi::Retry).to receive(:restart).and_raise(StandardError, 'Bamboo unavailable')
        end

        it 'releases the claim so the next retry is not dropped as a duplicate' do
          expect { github_retry.start }.to raise_error(StandardError, 'Bamboo unavailable')
          expect(check_suite.reload.retry_requested_at).to be_nil
        end
      end

      context 'when Bamboo no longer runs the build' do
        before { allow(BambooCi::Result).to receive(:active?).and_return(false) }

        it 'retries without sending a stop' do
          expect(github_retry.start).to eq([200, 'Retrying failure jobs'])
          expect(BambooCi::StopPlan).not_to have_received(:build)
        end
      end

      context 'when Bamboo does not confirm the restart' do
        before do
          allow(BambooCi::Retry).to receive(:restart).and_return(nil)
          allow(fake_github_check).to receive(:failure)
          allow(SlackBot.instance).to receive(:stage_finished_notification)
        end

        it 'puts the retried checks back to failure and releases the claim' do
          expect(github_retry.start).to eq([502, 'Bamboo did not restart the build'])

          expect(ci_job_checkout_code.reload.status).to eq('failure')
          expect(ci_job_build_stage.reload.status).to eq('failure')
          expect(check_suite.reload.retry_requested_at).to be_nil
        end

        it 'puts the retry counters back to the attempt that failed' do
          github_retry.start

          expect(ci_job_checkout_code.reload.retry).to eq(0)
          expect(check_suite.reload.retry).to eq(0)
        end

        context 'when GitHub fails while reverting a check' do
          let(:delayed) { double('delayed', sync: true) }

          before do
            allow(fake_github_check).to receive(:failure).and_raise(Octokit::ServerError)
            allow(RevertRetryCheck).to receive(:delay).and_return(delayed)
          end

          it 'still releases the claim' do
            expect(github_retry.start).to eq([502, 'Bamboo did not restart the build'])
            expect(check_suite.reload.retry_requested_at).to be_nil
          end

          it 'saves the checks as failure so the next retry is accepted' do
            github_retry.start

            expect(ci_job_build_stage.reload.status).to eq('failure')
            expect(ci_job_checkout_code.reload.status).to eq('failure')
          end

          it 'updates GitHub later' do
            github_retry.start

            expect(RevertRetryCheck)
              .to have_received(:delay).with(hash_including(queue: 'revert_retry_check')).at_least(:once)
            expect(delayed).to have_received(:sync).with('Stage', ci_job_build_stage.id, anything)
          end
        end
      end

      context 'when a retry for the same check suite has just started' do
        before { check_suite.update(retry_requested_at: 1.second.ago) }

        it 'ignores the duplicate without stopping or restarting Bamboo' do
          expect(github_retry.start).to eq([202, 'Retry already in progress'])
          expect(BambooCi::StopPlan).not_to have_received(:build)
          expect(BambooCi::Retry).not_to have_received(:restart)
          expect(ci_job.reload.status).to eq('failure')
        end
      end
    end

    context 'when Ci Job is failure and checkout code is stage' do
      let(:check_suite) { create(:check_suite) }
      let(:stage) { create(:stage, :failure, check_suite: check_suite) }
      let(:ci_job) { create(:ci_job, check_suite: check_suite, status: 'failure', stage: stage) }
      let(:fake_client) { Octokit::Client.new }
      let(:fake_github_check) { Github::Check.new(nil) }
      let(:ci_job_build_stage) { create(:stage, :failure, :can_not_retry, check_suite: check_suite, status: 'failure') }
      let(:ci_job_checkout_code) do
        create(:ci_job, check_suite: check_suite, status: 'failure', stage: ci_job_build_stage)
      end

      let(:payload) do
        {
          'check_run' => {
            'id' => ci_job_build_stage.check_ref
          }
        }
      end
      let(:output) do
        {
          output:
            {
              title: 'Failure',
              summary: 'Failure'
            }
        }
      end

      before do
        allow(Octokit::Client).to receive(:new).and_return(fake_client)
        allow(fake_client).to receive(:find_app_installations).and_return([{ 'id' => 1 }])
        allow(fake_client).to receive(:create_app_installation_access_token).and_return({ 'token' => 1 })

        allow(Github::Check).to receive(:new).and_return(fake_github_check)
        allow(fake_github_check).to receive(:create).and_return(stage.check_suite)
        allow(fake_github_check).to receive(:get_check_run).and_return(output)
        allow(fake_github_check).to receive(:queued)
        allow(fake_github_check).to receive(:failure)
        allow(fake_github_check).to receive(:fetch_username).and_return({})

        allow(BambooCi::StopPlan).to receive(:build)
        allow(BambooCi::Result).to receive(:active?).and_return(true)
        allow(BambooCi::Retry).to receive(:restart).and_return(Net::HTTPOK.new('1.1', '200', 'OK'))

        allow(SlackBot.instance).to receive(:invalid_rerun_group)

        ci_job
        ci_job_checkout_code
      end

      it 'must returns success' do
        expect(github_retry.start).to eq([200, 'Retrying failure jobs'])
        expect(ci_job.reload.status).to eq('queued')
      end

      it 'must still have its previous status' do
        expect(ci_job_checkout_code.reload.status).to eq('failure')
      end
    end

    context 'when Ci Job is failure but has job running' do
      let(:payload) do
        {
          'check_run' => {
            'id' => stage1.check_ref
          }
        }
      end
      let(:payload2) do
        {
          'check_run' => {
            'id' => stage2.check_ref
          }
        }
      end
      let(:pr_number) { check_suite.pull_request.github_pr_id }
      let(:check_suite) { create(:check_suite) }
      let(:stage1) { create(:stage, :failure, check_suite: check_suite) }
      let(:stage2) { create(:stage, :in_progress, check_suite: check_suite) }
      let(:ci_job1) { create(:ci_job, check_suite: check_suite, status: 'failure', stage: stage1) }
      let(:ci_job2) { create(:ci_job, check_suite: check_suite, status: 'failure', stage: stage2) }
      let(:ci_job_running) { create(:ci_job, check_suite: check_suite, status: 'in_progress', stage: stage2) }
      let(:fake_config) { GitHubApp::Configuration.instance }
      let(:fake_client) { Octokit::Client.new }
      let(:fake_github_check) { Github::Check.new(nil) }
      let(:url) { 'https://test.free' }
      let(:output1) do
        {
          output:
            {
              title: '',
              summary: 'Cannot rerun because there are still tests running'
            }
        }
      end
      let(:output2) do
        {
          output:
            {
              title: '',
              summary: ''
            }
        }
      end
      let(:reason) do
        "PR <https://github.com/Unit/Test/pull/#{pr_number}|##{pr_number}> " \
          'tried to perform a partial rerun, but there were still tests running.'
      end

      before do
        stub_request(:post, "#{url}/github/comment").to_return(status: 200, body: '', headers: {})
        stub_request(:post, "#{url}/github/user").to_return(status: 200, body: '', headers: {})

        allow(GitHubApp::Configuration).to receive(:instance).and_return(fake_config)
        allow(fake_config).to receive(:config).and_return({ 'slack_bot_url' => url, 'github_apps' => [{}] })

        allow(Octokit::Client).to receive(:new).and_return(fake_client)
        allow(fake_client).to receive(:find_app_installations).and_return([{ 'id' => 1 }])
        allow(fake_client).to receive(:create_app_installation_access_token).and_return({ 'token' => 1 })

        allow(Github::Check).to receive(:new).and_return(fake_github_check)
        allow(fake_github_check).to receive(:create).and_return(check_suite)
        allow(fake_github_check).to receive(:queued)
        allow(fake_github_check).to receive(:failure)
        allow(fake_github_check).to receive(:get_check_run).with(stage1.check_ref).and_return(output1)
        allow(fake_github_check).to receive(:get_check_run).with(stage2.check_ref).and_return(output2)

        allow(BambooCi::StopPlan).to receive(:build)
        allow(BambooCi::Result).to receive(:active?).and_return(true)
        allow(BambooCi::Retry).to receive(:restart).and_return(Net::HTTPOK.new('1.1', '200', 'OK'))

        create(:pull_request_subscription, pull_request: check_suite.pull_request, target: pr_number)

        ci_job1
        ci_job2
        ci_job_running
      end

      it 'must not allow running again and set job as failure' do
        expect(github_retry.start).to eq([406, reason])
        expect(ci_job1.reload.status).to eq('failure')
        expect(ci_job2.reload.status).to eq('failure')
      end

      it 'must not change tests status' do
        described_class.new(payload2).start
        expect(ci_job1.reload.status).to eq('failure')
        expect(ci_job2.reload.status).to eq('failure')
      end
    end
  end
end
