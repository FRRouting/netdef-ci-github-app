#  SPDX-License-Identifier: BSD-2-Clause
#
#  action_spec.rb
#  Part of NetDEF CI System
#
#  Copyright (c) 2023 by
#  Network Device Education Foundation, Inc. ("NetDEF")
#
#  frozen_string_literal: true

describe Github::Build::Action do
  let(:action) { described_class.new(check_suite, fake_github_check, jobs, 'Tato') }
  let(:fake_client) { Octokit::Client.new }
  let(:fake_github_check) { Github::Check.new(nil) }
  let(:check_suite) { create(:check_suite) }
  let(:stage) { create(:stage, name: 'Build', check_suite: check_suite) }
  let(:jobs) do
    [
      {
        name: ci_job.name,
        job_ref: ci_job.job_ref,
        stage: stage.configuration.bamboo_stage_name
      }
    ]
  end

  before do
    allow(Octokit::Client).to receive(:new).and_return(fake_client)
    allow(fake_client).to receive(:find_app_installations).and_return([{ 'id' => 1 }])
    allow(fake_client).to receive(:create_app_installation_access_token).and_return({ 'token' => 1 })

    allow(File).to receive(:read).and_return('')
    allow(OpenSSL::PKey::RSA).to receive(:new).and_return(OpenSSL::PKey::RSA.new(2048))

    allow(Octokit::Client).to receive(:new).and_return(fake_client)
    allow(fake_client).to receive(:find_app_installations).and_return([{ 'id' => 1 }])
    allow(fake_client).to receive(:create_app_installation_access_token).and_return({ 'token' => 1 })

    allow(Github::Check).to receive(:new).and_return(fake_github_check)
    allow(fake_github_check).to receive(:create).and_return(ci_job.check_suite)
    allow(fake_github_check).to receive(:failure).and_return(ci_job.check_suite)
    allow(fake_github_check).to receive(:in_progress).and_return(ci_job.check_suite)
    allow(fake_github_check).to receive(:skipped).and_return(ci_job.check_suite)
    allow(fake_github_check).to receive(:success).and_return(ci_job.check_suite)
    allow(fake_github_check).to receive(:cancelled).and_return(ci_job.check_suite)
    allow(fake_github_check).to receive(:queued).and_return(ci_job.check_suite)
    allow(fake_github_check).to receive(:check_runs_for_ref).and_return({})
    allow(BambooCi::Result).to receive(:fetch).and_return({})
    allow(BambooCi::PlanSpecs).to receive(:jobs).and_return(nil)

    allow(TimeoutExecution).to receive_message_chain(:delay, :timeout).and_return(true)

    stage
  end

  context 'when previous check suite has old tests' do
    let(:ci_job) { create(:ci_job, stage: stage, check_suite: check_suite) }
    let(:old_test) { create(:ci_job, stage: stage, check_suite: check_suite) }
    let(:skip_info) do
      {
        check_runs: [
          {
            app: {
              name: 'NetDEF CI Hook'
            },
            name: old_test.name,
            id: 1
          }
        ]
      }
    end

    before do
      old_test
      allow(Stage).to receive(:create).and_return(stage)
      allow(stage).to receive(:persisted?).and_return(false)
      allow(fake_github_check).to receive(:check_runs_for_ref).and_return(skip_info)
    end

    it 'must create a stage' do
      action.create_summary(rerun: false)
      expect(check_suite.reload.stages.size).to eq(1)
    end
  end

  context 'when previous check suite has old tests - but wrong app' do
    let(:ci_job) { create(:ci_job, stage: stage, check_suite: check_suite) }
    let(:old_test) { create(:ci_job, stage: stage, check_suite: check_suite) }
    let(:skip_info) do
      {
        check_runs: [
          {
            app: {
              name: 'NetDEF CI'
            },
            name: old_test.name,
            id: 1
          }
        ]
      }
    end

    before do
      old_test
      allow(Stage).to receive(:create).and_return(stage)
      allow(stage).to receive(:persisted?).and_return(false)
      allow(fake_github_check).to receive(:check_runs_for_ref).and_return(skip_info)
    end

    it 'must create a stage' do
      action.create_summary(rerun: false)
      expect(check_suite.reload.stages.size).to eq(1)
    end
  end

  context 'when could not create stage' do
    let(:ci_job) { create(:ci_job, stage: stage, check_suite: check_suite) }

    before do
      allow(Stage).to receive(:create).and_return(stage)
      allow(stage).to receive(:persisted?).and_return(false)
    end

    it 'must create a stage' do
      action.create_summary(rerun: false)
      expect(check_suite.reload.stages.size).to eq(1)
    end
  end

  context 'when stage can not retry' do
    let(:ci_job) { create(:ci_job, :failure, stage: stage, check_suite: check_suite) }

    before do
      ci_job
      stage.update(status: :failure)
      stage.configuration.update(can_retry: false)
    end

    it 'must not change' do
      action.create_summary(rerun: true)
      expect(stage.reload.status).to eq('failure')
      expect(ci_job.reload.status).to eq('failure')
    end
  end

  context 'when stage start_in_progress' do
    let(:ci_job) { create(:ci_job, :failure, stage: stage, check_suite: check_suite) }

    before do
      ci_job
      stage.update(status: :failure)
      stage.configuration.update(start_in_progress: true)
    end

    it 'must not change' do
      action.create_summary(rerun: true)
      expect(stage.reload.status).to eq('in_progress')
    end
  end

  context 'when stage does not exists' do
    let(:ci_job) { create(:ci_job) }
    let(:check_suite_new) { create(:check_suite) }

    before do
      stage.configuration.update(start_in_progress: true)
      described_class.new(check_suite_new, fake_github_check, jobs,
                          check_suite_new.pull_request.plans.last.name).create_summary(rerun: false)
    end

    it 'must not change' do
      expect(check_suite_new.reload.stages.order(id: :asc).first.status).to eq('queued')
    end
  end

  describe '#stage_name' do
    let(:ci_job) { create(:ci_job, check_suite: check_suite, stage: stage) }
    let(:stage_config) { stage.configuration }
    let(:repository) { check_suite.pull_request.repository }
    let(:multi_plan) { true }
    let(:stage_name) { action.send(:stage_name, stage_config) }

    before { allow(GitHubApp::Configuration.instance).to receive(:multi_plan?).and_return(multi_plan) }

    context 'when the repository has several plans that now belong to another pull request' do
      before do
        other_pull_request = create(:pull_request, github_pr_id: 99, repository: repository)
        create_list(:plan, 2, github_repo_name: repository, pull_request: other_pull_request)
      end

      it 'keeps the plan suffix' do
        expect(stage_name).to eq("#{stage_config.github_check_run_name} - Tato")
      end
    end

    context 'when the repository has a single plan' do
      before { create(:plan, github_repo_name: repository) }

      it 'uses the bare check run name' do
        expect(stage_name).to eq(stage_config.github_check_run_name)
      end
    end

    context 'when multi plan is disabled' do
      let(:multi_plan) { false }

      it 'uses the bare check run name' do
        expect(stage_name).to eq(stage_config.github_check_run_name)
      end
    end
  end

  context 'when stage is the Final' do
    let(:ci_job) { create(:ci_job, name: 'Final') }
    let(:check_suite_new) { create(:check_suite) }

    before do
      stage.configuration.update(start_in_progress: true)
      described_class.new(check_suite_new, fake_github_check, [ci_job],
                          check_suite_new.pull_request.plans.last.name).create_summary(rerun: false)
    end

    it 'must not change' do
      expect { described_class.new(check_suite_new, fake_github_check, [ci_job], '').create_summary(rerun: false) }
        .not_to raise_error
    end
  end

  context 'when resuming a summary that an earlier attempt left half done' do
    let(:ci_job) { create(:ci_job, stage: stage, check_suite: check_suite) }

    it 'creates the missing check run of a stage that has none' do
      stage.update(check_ref: nil)

      action.create_summary(resume: true)

      expect(fake_github_check).to have_received(:create).with('[CI] Build', output: anything)
      expect(stage.reload.check_ref).not_to be_nil
    end

    it 'does not create a new check run for a stage that already has one' do
      action.create_summary(resume: true)

      expect(fake_github_check).not_to have_received(:create).with('[CI] Build', output: anything)
    end

    it 'puts a start-in-progress stage in progress' do
      stage.configuration.update(start_in_progress: true)

      action.create_summary(resume: true)

      expect(stage.reload.status).to eq('in_progress')
    end

    it 'does not move a start-in-progress stage that Bamboo already finished back to in progress' do
      stage.configuration.update(start_in_progress: true)
      stage.update(status: :success)
      allow(fake_github_check).to receive(:in_progress)

      action.create_summary(resume: true)

      expect(stage.reload.status).to eq('success')
      expect(fake_github_check).not_to have_received(:in_progress).with(stage.check_ref, anything)
    end

    it 'does not move a cancelled start-in-progress stage back to in progress' do
      stage.configuration.update(start_in_progress: true)
      stage.update(status: :cancelled)

      action.create_summary(resume: true)

      expect(stage.reload.status).to eq('cancelled')
    end

    it 'does not duplicate CI jobs that already exist' do
      ci_job

      expect { action.create_summary(resume: true) }.not_to change(CiJob, :count)
    end

    it 'creates the stages that do not exist yet' do
      config = create(:stage_configuration, github_check_run_name: 'Missing Stage')

      action.create_summary(resume: true)

      expect(Stage.find_by(check_suite: check_suite, configuration: config)).not_to be_nil
    end
  end

  context 'when the summary is created again for the same check suite' do
    let(:ci_job) { create(:ci_job, stage: stage, check_suite: check_suite) }
    let(:delayed) { double('delayed TimeoutExecution', timeout: true) }

    def timeout_job(suite_id)
      Delayed::Job.create!(
        queue: 'timeout_execution',
        handler: "--- !ruby/object:Delayed::PerformableMethod\nobject: !ruby/class 'TimeoutExecution'\n" \
                 "method_name: :timeout\nargs:\n- #{suite_id}\n"
      )
    end

    before { allow(TimeoutExecution).to receive(:delay).and_return(delayed) }

    it 'does not queue a second timeout worker' do
      timeout_job(check_suite.id)

      action.create_summary(resume: true)

      expect(delayed).not_to have_received(:timeout)
    end

    it 'queues one when only another check suite has a timeout worker' do
      timeout_job("#{check_suite.id}0")

      action.create_summary(resume: true)

      expect(delayed).to have_received(:timeout).with(check_suite.id)
    end
  end

  context 'when a job has no GitHub Check tasks in Bamboo' do
    let(:check_suite) { create(:check_suite, bamboo_ci_ref: 'FRR-PULLREQ3-25201') }
    let(:ci_job) { build(:ci_job, stage: stage, check_suite: check_suite, job_ref: 'FRR-PULLREQ3-U2604-25201') }
    let(:specs) { { 'FRR-PULLREQ3-U2604' => { name: ci_job.name, commands: ['make'] } } }

    before do
      allow(BambooCi::PlanSpecs).to receive(:jobs).and_return(specs)
      allow(Github::Build::JobsWithoutWebhook).to receive(:schedule)
      allow(Github::Build::JobsWithoutWebhook).to receive(:detect_later)
    end

    # The Bamboo Specs are read in a Delayed Job, not inside the GitHub webhook that runs this.
    it 'creates the job with the hook behaviour and leaves the detection to a Delayed Job' do
      action.create_summary

      expect(CiJob.find_by(job_ref: ci_job.job_ref).webhook).to be(true)
      expect(BambooCi::PlanSpecs).not_to have_received(:jobs)
      expect(Github::Build::JobsWithoutWebhook).to have_received(:detect_later).with(check_suite)
      expect(Github::Build::JobsWithoutWebhook).not_to have_received(:schedule)
    end

    # An earlier attempt may have saved every job and failed before queuing the detection.
    it 'detects again when a resumed setup creates no job' do
      action.create_summary
      described_class.new(check_suite, fake_github_check, jobs, 'Tato').create_summary(resume: true)

      expect(Github::Build::JobsWithoutWebhook).to have_received(:detect_later).with(check_suite).twice
      expect(Github::Build::JobsWithoutWebhook).not_to have_received(:schedule)
    end
  end
end
