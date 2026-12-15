#  SPDX-License-Identifier: BSD-2-Clause
#
#  finished_spec.rb
#  Part of NetDEF CI System
#
#  Copyright (c) 2024 by
#  Network Device Education Foundation, Inc. ("NetDEF")
#
#  frozen_string_literal: true

describe Github::PlanExecution::Finished do
  let(:fake_client) { Octokit::Client.new }
  let(:fake_github_check) { Github::Check.new(nil) }
  let(:pla_exec) { described_class.new(payload) }
  let(:check_suite) { create(:check_suite, :with_in_progress) }
  let(:url) do
    "https://127.0.0.1/rest/api/latest/result/#{check_suite.bamboo_ci_ref}?expand=stages.stage.results,artifacts"
  end

  let(:url_status) do
    "https://127.0.0.1/rest/api/latest/result/status/#{check_suite.bamboo_ci_ref}"
  end
  let(:build_status) { { 'currentStage' => 'Final', 'finished' => true } }
  let(:subscription) { create(:pull_request_subscription, target: check_suite.pull_request.github_pr_id) }

  before do
    allow(File).to receive(:read).and_return('')
    allow(OpenSSL::PKey::RSA).to receive(:new).and_return(OpenSSL::PKey::RSA.new(2048))
    allow(Netrc).to receive(:read).and_return({ 'ci1.netdef.org' => %w[user password] })

    check_suite
    subscription

    allow(Octokit::Client).to receive(:new).and_return(fake_client)
    allow(fake_client).to receive(:find_app_installations).and_return([{ 'id' => 1 }])
    allow(fake_client).to receive(:create_app_installation_access_token).and_return({ 'token' => 1 })

    allow(Github::Check).to receive(:new).and_return(fake_github_check)
    allow(fake_github_check).to receive(:create).and_return(check_suite)
    allow(fake_github_check).to receive(:failure).and_return(check_suite)
    allow(fake_github_check).to receive(:in_progress).and_return(check_suite)
    allow(fake_github_check).to receive(:skipped).and_return(check_suite)
    allow(fake_github_check).to receive(:success).and_return(check_suite)
    allow(fake_github_check).to receive(:cancelled).and_return(check_suite)
    allow(fake_github_check).to receive(:queued).and_return(check_suite)

    allow(SlackBot.instance).to receive(:notify_success)
    allow(SlackBot.instance).to receive(:notify_errors)
    allow(SlackBot.instance).to receive(:notify_cancelled)
    allow(SlackBot.instance).to receive(:execution_finished_notification)
    allow(SlackBot.instance).to receive(:stage_in_progress_notification)
    allow(SlackBot.instance).to receive(:stage_finished_notification)

    stub_request(:get, url)
      .with(
        headers: {
          'Accept' => %w[*/* application/json],
          'Accept-Encoding' => 'gzip;q=1.0,deflate;q=0.6,identity;q=0.3',
          'Authorization' => 'Basic dXNlcjpwYXNzd29yZA==',
          'Host' => '127.0.0.1',
          'User-Agent' => 'Ruby'
        }
      )
      .to_return(status: status, body: body.to_json, headers: {})

    stub_request(:get, url_status)
      .with(
        headers: {
          'Accept' => %w[*/* application/json],
          'Accept-Encoding' => 'gzip;q=1.0,deflate;q=0.6,identity;q=0.3',
          'Authorization' => 'Basic dXNlcjpwYXNzd29yZA==',
          'Host' => '127.0.0.1',
          'User-Agent' => 'Ruby'
        }
      )
      .to_return(status: status, body: build_status.to_json, headers: {})
  end

  describe 'Finishing execution' do
    context 'when receives a valid payload - but stages does not have tests' do
      let(:check_suite) { create(:check_suite, :with_stages) }
      let(:status) { 200 }
      let(:body) do
        {
          'stages' => {
            'stage' => [
              {
                'results' => {
                  'result' =>
                    check_suite.ci_jobs.map { |job| { 'buildResultKey' => job.job_ref, 'state' => 'Successful' } }
                }
              }
            ]
          }
        }
      end
      let(:payload) { { 'bamboo_ref' => check_suite.bamboo_ci_ref } }

      it 'must returns error' do
        expect(pla_exec.finished).to eq([200, 'Finished'])
      end
    end

    context 'when receives a valid payload - but result has error' do
      let(:status) { 200 }
      let(:body) do
        {
          'status-code' => 400
        }
      end
      let(:payload) { { 'bamboo_ref' => check_suite.bamboo_ci_ref } }

      before do
        stub_request(:get, url)
          .with(
            headers: {
              'Accept' => %w[*/* application/json],
              'Accept-Encoding' => 'gzip;q=1.0,deflate;q=0.6,identity;q=0.3',
              'Authorization' => 'Basic dXNlcjpwYXNzd29yZA==',
              'Host' => '127.0.0.1',
              'User-Agent' => 'Ruby'
            }
          )
          .to_return(status: status, body: body.to_json, headers: {})
      end

      it 'must returns error' do
        expect(pla_exec.finished).to eq([200, 'Finished'])
      end
    end

    context 'when receives a valid payload - Successful' do
      let(:status) { 200 }
      let(:body) do
        {
          'stages' => {
            'stage' => [
              {
                'results' => {
                  'result' =>
                    check_suite.ci_jobs.map { |job| { 'buildResultKey' => job.job_ref, 'state' => 'Successful' } }
                }
              }
            ]
          }
        }
      end
      let(:payload) { { 'bamboo_ref' => check_suite.bamboo_ci_ref } }

      it 'must returns error' do
        expect(pla_exec.finished).to eq([200, 'Finished'])
      end
    end

    context 'when receives a valid payload - Failed' do
      let(:status) { 200 }
      let(:body) do
        {
          'stages' => {
            'stage' => [
              {
                'results' => {
                  'result' =>
                    check_suite.ci_jobs.map { |job| { 'buildResultKey' => job.job_ref, 'state' => 'Failed' } }
                }
              }
            ]
          }
        }
      end
      let(:payload) { { 'bamboo_ref' => check_suite.bamboo_ci_ref } }

      it 'must returns error' do
        expect(pla_exec.finished).to eq([200, 'Finished'])
      end
    end

    context 'when receives a valid payload - Unknown' do
      let(:status) { 200 }
      let(:body) do
        {
          'stages' => {
            'stage' => [
              {
                'results' => {
                  'result' =>
                    check_suite.ci_jobs.map { |job| { 'buildResultKey' => job.job_ref, 'state' => 'Unknown' } }
                }
              }
            ]
          }
        }
      end
      let(:payload) { { 'bamboo_ref' => check_suite.bamboo_ci_ref } }

      it 'must returns error' do
        expect(pla_exec.finished).to eq([200, 'Finished'])
      end
    end

    context 'when receives a valid payload - DONE' do
      let(:status) { 200 }
      let(:body) do
        {
          'stages' => {
            'stage' => [
              {
                'results' => {
                  'result' =>
                    check_suite.ci_jobs.map { |job| { 'buildResultKey' => job.job_ref, 'state' => 'DONE' } }
                }
              }
            ]
          }
        }
      end
      let(:payload) { { 'bamboo_ref' => check_suite.bamboo_ci_ref } }

      it 'must returns error' do
        expect(pla_exec.finished).to eq([200, 'Finished'])
      end
    end

    context 'when receives a hanged check suite' do
      let(:status) { 200 }
      let(:body) do
        {
          'stages' => {
            'stage' => [
              {
                'results' => {
                  'result' =>
                    check_suite.ci_jobs.map { |job| { 'buildResultKey' => job.job_ref, 'state' => 'Successful' } }
                }
              }
            ]
          }
        }
      end
      let(:payload) { { 'bamboo_ref' => check_suite.bamboo_ci_ref } }
      let(:build_status) { { 'currentStage' => 'Build', 'progress' => { 'percentageCompleted' => 4.0 } } }

      it 'must returns error' do
        expect(pla_exec.finished).to eq([200, 'Finished'])
      end
    end

    context 'when receives a stopped check suite' do
      let(:status) { 200 }
      let(:body) do
        {
          'stages' => {
            'stage' => [
              {
                'results' => {
                  'result' =>
                    check_suite.ci_jobs.map { |job| { 'buildResultKey' => job.job_ref, 'state' => 'Successful' } }
                }
              }
            ]
          }
        }
      end
      let(:payload) { { 'bamboo_ref' => check_suite.bamboo_ci_ref } }
      let(:build_status) { { 'currentStage' => 'Build', 'message' => 'Stopped by Github' } }

      it 'must returns error' do
        expect(pla_exec.finished).to eq([200, 'Finished'])
      end
    end

    context 'when receives an invalid Job' do
      let(:status) { 200 }
      let(:body) do
        {
          'stages' => {
            'stage' => [
              {
                'results' => {
                  'result' =>
                    check_suite.ci_jobs.map { { 'buildResultKey' => 'test', 'state' => 'Successful' } }
                }
              }
            ]
          }
        }
      end
      let(:payload) { { 'bamboo_ref' => check_suite.bamboo_ci_ref } }
      let(:build_status) { { 'currentStage' => 'Build', 'message' => 'Stopped by Github' } }

      it 'must returns error' do
        expect(pla_exec.finished).to eq([200, 'Finished'])
      end
    end

    context 'when receives an invalid check suite' do
      let(:status) { 200 }
      let(:body) do
        {
          'stages' => {
            'stage' => [
              {
                'results' => {
                  'result' =>
                    check_suite.ci_jobs.map { |job| { 'buildResultKey' => job.job_ref, 'state' => 'Successful' } }
                }
              }
            ]
          }
        }
      end
      let(:payload) { { 'bamboo_ref' => 0 } }

      it 'must returns error' do
        expect(pla_exec.finished).to eq([404, 'Check Suite not found'])
      end
    end

    context 'when receives an in_progress check suite' do
      let(:status) { 200 }
      let(:body) do
        {
          'stages' => {
            'stage' => [
              {
                'results' => {
                  'result' =>
                    check_suite.ci_jobs.map { |job| { 'buildResultKey' => job.job_ref, 'state' => 'Successful' } }
                }
              }
            ]
          }
        }
      end
      let(:payload) { { 'bamboo_ref' => check_suite.bamboo_ci_ref } }
      let(:build_status) { { 'currentStage' => 'Build' } }

      it 'must returns error' do
        expect(pla_exec.finished).to eq([200, 'Still running'])
      end
    end

    context 'when ci_job.job_ref is nil and not current execution' do
      let(:status) { 200 }
      let(:ci_job) { check_suite.ci_jobs.last }
      let(:check_suite) { create(:check_suite, :with_stages_and_jobs, :with_running_ci_jobs) }
      let(:payload) { { 'bamboo_ref' => check_suite.bamboo_ci_ref } }
      let(:summary) { double(build_summary: nil) }
      let(:body) do
        {
          'stages' => {
            'stage' => [
              {
                'results' => {
                  'result' => [ci_job]
                }
              }
            ]
          }
        }
      end

      before do
        allow(ci_job).to receive(:enqueue)
        allow(check_suite).to receive(:ci_jobs).and_return([ci_job])
        allow(Github::Check).to receive(:new).and_return(fake_github_check)
        allow(check_suite.pull_request).to receive(:current_execution?).and_return(false)
        allow(Github::Build::Summary).to receive(:new).and_return(summary)
        allow(summary).to receive(:build_summary)
        allow_any_instance_of(PullRequest).to receive(:current_execution?).and_return(false)
      end

      it 'enqueues the ci_job and returns false' do
        expect(pla_exec.finished).to eq([200, 'Finished'])
      end
    end
  end
end

describe Github::PlanExecution::Finished, 'lookup and Bamboo failures' do
  let(:github_check) { instance_double(Github::Check) }

  before do
    allow(Github::Check).to receive(:new).and_return(github_check)
  end

  describe 'check suite lookup' do
    let!(:target) { create(:check_suite) }

    before { create(:check_suite, bamboo_ci_ref: nil) }

    it 'finds the suite by id without matching suites that have no Bamboo reference' do
      finished = described_class.new({ 'check_suite_id' => target.id, 'hanged' => true })

      expect(finished.instance_variable_get(:@check_suite)).to eq(target)
    end

    it 'finds nothing when the payload has no reference' do
      expect(described_class.new({}).finished).to eq([404, 'Check Suite not found'])
    end
  end

  describe 'when Bamboo is unreachable' do
    let(:check_suite) { create(:check_suite) }
    let(:finished) { described_class.new(payload) }

    before do
      allow(finished).to receive_messages(get_request: nil, get_request_with_status: nil)
    end

    context 'when the suite is not hanged' do
      let(:payload) { { 'bamboo_ref' => check_suite.bamboo_ci_ref } }

      it 'assumes the build is still running' do
        expect(finished.finished).to eq([200, 'Still running'])
      end
    end

    context 'when the suite is hanged' do
      let(:payload) { { 'check_suite_id' => check_suite.id, 'hanged' => true } }

      it 'finishes the suite without raising' do
        expect(finished.finished).to eq([200, 'Finished'])
      end
    end
  end

  describe '#in_progress?' do
    let(:finished) { described_class.new({ 'bamboo_ref' => create(:check_suite).bamboo_ci_ref }) }

    it 'treats a status without currentStage as running' do
      expect(finished.in_progress?({ 'finished' => false })).to be(true)
    end
  end

  describe '#in_progress? when Bamboo refuses the credentials' do
    let(:finished) { described_class.new({ 'check_suite_id' => create(:check_suite).id }) }

    it 'does not take a 401 or 403 answer as a stopped build' do
      expect(finished.in_progress?({ 'message' => 'Unauthorized', 'status-code' => 401 })).to be(true)
      expect(finished.in_progress?({ 'message' => 'Forbidden', 'status-code' => 403 })).to be(true)
    end

    it 'still takes a deleted build as stopped' do
      expect(finished.in_progress?({ 'message' => 'Not found', 'status-code' => 404 })).to be(false)
    end
  end

  describe 'when Bamboo refuses the build status request with a body that only has a message' do
    let(:check_suite) { create(:check_suite, :with_in_progress) }
    let(:payload) { { 'bamboo_ref' => check_suite.bamboo_ci_ref } }
    let(:pla_exec) { described_class.new(payload) }
    let(:url_status) { "https://127.0.0.1/rest/api/latest/result/status/#{check_suite.bamboo_ci_ref}" }

    before do
      allow(Netrc).to receive(:read).and_return({ 'ci1.netdef.org' => %w[user password] })
      allow(Github::Check).to receive(:new).and_return(instance_double(Github::Check, skipped: true))
      allow(SlackBot.instance).to receive(:execution_finished_notification)

      stub_request(:get, %r{/rest/api/latest/result/#{check_suite.bamboo_ci_ref}\?})
        .to_return(status: 200, body: {}.to_json)
      stub_request(:get, url_status).to_return(status: 401, body: { 'message' => 'Unauthorized' }.to_json)
    end

    it 'keeps the HTTP status and does not skip the running jobs' do
      expect(pla_exec.finished).to eq([200, 'Still running'])
      expect(check_suite.ci_jobs.reload.pluck(:status).uniq).to eq(['in_progress'])
    end

    it 'still takes a 404 with only a message as a stopped build' do
      stub_request(:get, url_status).to_return(status: 404, body: { 'message' => 'Not found' }.to_json)

      expect(pla_exec.in_progress?(pla_exec.send(:fetch_build_status))).to be(false)
    end
  end
end

describe Github::PlanExecution::Finished, 'execution Bamboo already finished' do
  let(:client) { instance_double(Octokit::Client) }
  let(:check_suite) { create(:check_suite) }
  let(:payload) { { 'bamboo_ref' => check_suite.bamboo_ci_ref } }
  let(:url_status) { "https://127.0.0.1/rest/api/latest/result/status/#{check_suite.bamboo_ci_ref}" }
  let(:life_cycle) { 'Finished' }

  def stage_for(name, position, status)
    configuration = create(:stage_configuration, github_check_run_name: name, position: position, mandatory: true)
    create(:stage, check_suite: check_suite, name: name, configuration: configuration, status: status)
  end

  def job_in(stage, name, status)
    create(:ci_job, check_suite: check_suite, stage: stage, name: name, status: status, check_ref: nil)
  end

  def bamboo_job(job, state) = { 'buildResultKey' => job.job_ref, 'state' => state, 'lifeCycleState' => 'Finished' }

  before do
    allow(File).to receive(:read).and_return('')
    allow(OpenSSL::PKey::RSA).to receive(:new).and_return(OpenSSL::PKey::RSA.new(2048))
    allow(Netrc).to receive(:read).and_return({ 'ci1.netdef.org' => %w[user password] })
    allow(Octokit::Client).to receive(:new).and_return(client)
    allow(client).to receive_messages(find_app_installations: [{ 'id' => 1 }],
                                      create_app_installation_access_token: { token: 1 },
                                      create_check_run: double(id: 99))
    allow(client).to receive(:update_check_run) { |_repo, id, opts| { id: id, conclusion: opts[:conclusion] } }
    allow(SlackBot.instance).to receive_messages(notify_success: nil, notify_errors: nil,
                                                 execution_finished_notification: nil,
                                                 stage_in_progress_notification: nil,
                                                 stage_finished_notification: nil)

    result = { 'lifeCycleState' => life_cycle, 'stages' => { 'stage' => bamboo_stages } }
    stub_request(:get, %r{/rest/api/latest/result/#{check_suite.bamboo_ci_ref}\?})
      .to_return(status: 200, body: result.to_json)
  end

  # FRR-PULLREQ3-26317: both lost-hook jobs had finished in Bamboo, the check stayed in_progress for days.
  context 'when the last stage still waits for jobs whose hooks were lost' do
    let(:tests) { stage_for('Basic Tests', 3, :in_progress) }
    let!(:passed) { job_in(tests, 'TopoTests Part 2', :success) }
    let!(:failed) { job_in(tests, 'TopoTests Part 4', :failure) }
    let!(:never_started) { job_in(tests, 'AddressSanitizer', :queued) }
    let!(:never_finished) { job_in(tests, 'TopoTests Part 1', :in_progress) }
    let(:bamboo_stages) do
      results = [bamboo_job(passed, 'Successful'), bamboo_job(failed, 'Failed'),
                 bamboo_job(never_started, 'Successful'), bamboo_job(never_finished, 'Successful')]

      [{ 'results' => { 'result' => results } }]
    end

    before do
      stage_for('Verify Source', 1, :success)
      stage_for('Build', 2, :success)
    end

    context 'when the status probe answers that the build is not building' do
      before { stub_request(:get, url_status).to_return(status: 404, body: { 'message' => 'not building' }.to_json) }

      it 'closes the jobs and the stage' do
        expect(described_class.new(payload).finished).to eq([200, 'Finished'])

        expect([never_started, never_finished].map { |job| job.reload.status }).to eq(%w[success success])
        expect(tests.reload.status).to eq('failure')
      end
    end

    context 'when the status probe is refused' do
      before { stub_request(:get, url_status).to_return(status: 403, body: { 'message' => 'Forbidden' }.to_json) }

      it 'trusts the build result, which says the build is over' do
        expect(described_class.new(payload).finished).to eq([200, 'Finished'])
        expect(tests.reload.status).to eq('failure')
      end

      context 'when the build result says it is still running' do
        let(:life_cycle) { 'InProgress' }

        it 'keeps the execution open' do
          expect(described_class.new(payload).finished).to eq([200, 'Still running'])
          expect(never_finished.reload.status).to eq('in_progress')
        end
      end
    end

    context 'when the status probe answers an error page' do
      before { stub_request(:get, url_status).to_return(status: 502, body: '<html>Bad Gateway</html>') }

      it 'trusts the build result' do
        expect(described_class.new(payload).finished).to eq([200, 'Finished'])
      end
    end

    context 'when GitHub refuses the update of one job' do
      before do
        stub_request(:get, url_status).to_return(status: 404, body: { 'message' => 'not building' }.to_json)
        allow(SlackBot.instance).to receive(:notify_success).with(never_started).and_raise(StandardError, 'Slack down')
      end

      it 'still updates the other jobs and closes the stage' do
        expect(described_class.new(payload).finished).to eq([200, 'Finished'])

        expect(never_finished.reload.status).to eq('success')
        expect(tests.reload.status).to eq('failure')
      end
    end

    context 'when the GitHub update of one job raises' do
      before do
        stub_request(:get, url_status).to_return(status: 404, body: { 'message' => 'not building' }.to_json)
        never_finished.update(check_ref: 77)
        allow(client).to receive(:update_check_run).with(anything, '77', anything).and_raise(Octokit::ServerError)
      end

      it 'leaves that job open for the next run instead of skipping it' do
        expect(described_class.new(payload).finished).to eq([200, 'Finished'])

        expect(never_finished.reload.status).to eq('in_progress')
        expect(never_started.reload.status).to eq('success')
      end
    end
  end

  # FRR-PULLREQ3-26184: Checkout Code reported success, then failed in Bamboo; Verify Source stayed green and
  # the Build stage reported its 23 jobs that never ran as failures.
  context 'when a job reported success and then failed in Bamboo' do
    let(:verify) { stage_for('Verify Source', 1, :success) }
    let(:build) { stage_for('Build', 2, :in_progress) }
    let(:tests) { stage_for('Basic Tests', 3, :queued) }
    let!(:checkout) { job_in(verify, 'Checkout Code', :success) }
    let!(:compile) { job_in(build, 'Debian 12 amd64 build', :queued) }
    let!(:topotest) { job_in(tests, 'TopoTests Part 1', :queued) }
    let(:bamboo_stages) do
      [{ 'results' => { 'result' => [bamboo_job(checkout, 'Failed')] } },
       { 'results' => { 'result' => [bamboo_job(compile, 'Unknown')] } },
       { 'results' => { 'result' => [bamboo_job(topotest, 'Unknown')] } }]
    end

    before { stub_request(:get, url_status).to_return(status: 404, body: { 'message' => 'not building' }.to_json) }

    it 'fails the job and its stage' do
      described_class.new(payload).finished

      expect(checkout.reload.status).to eq('failure')
      expect(verify.reload.status).to eq('failure')
      expect(SlackBot.instance).to have_received(:notify_errors).with(checkout)
    end

    it 'cancels the next stages as never run instead of failing them' do
      described_class.new(payload).finished

      expect([build.reload.status, tests.reload.status]).to eq(%w[cancelled cancelled])
      expect(compile.reload.status).to eq('cancelled')
    end

    it 'keeps a job Bamboo also reports as successful' do
      passed = [checkout, compile, topotest].map do |job|
        { 'results' => { 'result' => [bamboo_job(job, 'Successful')] } }
      end
      stub_request(:get, %r{/rest/api/latest/result/#{check_suite.bamboo_ci_ref}\?})
        .to_return(status: 200, body: { 'lifeCycleState' => 'Finished', 'stages' => { 'stage' => passed } }.to_json)

      described_class.new(payload).finished

      expect(checkout.reload.status).to eq('success')
    end
  end
end
