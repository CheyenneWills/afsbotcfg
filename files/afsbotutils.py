{% raw %}
# -*- python -*-
# ex: set filetype=python:

import os
import configparser
import datetime
from buildbot.plugins import changes
from buildbot.plugins import reporters
from buildbot.plugins import schedulers
from buildbot.plugins import steps
from buildbot.plugins import util
from buildbot.plugins import worker

import settings
import email_templates
import forcegerritbuild
import watchedworker

#
# Base setup
#

BuildmasterConfig = c = {}

c['protocols'] = {'pb': {'port': 9989, 'timeout': 300}}
c['builders'] = []
c['workers'] = []
c['schedulers'] = []

c['configurators'] = [
    # Delete all logs older than one month every Sunday at noon.
    util.JanitorConfigurator(
        logHorizon=datetime.timedelta(weeks=4),
        hour=12,
        dayOfWeek=6
    ),
]
c['db'] = {'db_url' : 'sqlite:///state.sqlite'}

force_builders = {} # for schedulers

gerrit_lock = util.MasterLock("gerrit")
gerrit_lock_count = 1  # Max number of concurrent checkouts.

REPO = None
DEV = []
STABLE = []
OLDSTABLE = []
ALL = []
BRANCHES = []
ACTIVE = []

WORKERNAMES = set()

#
# Initialization
#

def afsBot_init(repo=None, dev=[], stable=[], oldstable=[]):
    global REPO, DEV, STABLE, OLDSTABLE, ALL, BRANCHES, ACTIVE

    REPO = repo
    DEV = dev
    STABLE = stable
    OLDSTABLE = oldstable

    ALL.extend(DEV)
    ALL.extend(STABLE)
    ALL.extend(OLDSTABLE)
    BRANCHES = ALL
    ACTIVE.extend(DEV)
    ACTIVE.extend(STABLE)

def add_workers(passwordcfg):
    global WORKERNAMES
    WORKERNAMES = set(passwordcfg.options('workers'))
    for name, password in passwordcfg.items('workers'):
        c['workers'].append(watchedworker.WatchedWorker(name, password))
#
# Class definitions
#

class RunTests(steps.Compile):
    name = 'test'
    warnOnFailure = 1
    description = ['testing']
    descriptionDone = ['test']
    command = ['make', 'check']

class BuildTests(steps.Compile):
    name='build tests'
    command = 'cd tests && make all'

class TapObserver(util.LogLineObserver):
    passed = 0
    failed = 0

    def outLineReceived(self, line):
        if line.startswith('ok'):
            self.passed += 1
        if line.startswith('not ok'):
            self.failed += 1

class VerboseRunTests(steps.ShellCommand):
    name = 'run tests'
    command = 'cd tests && cat TESTS | while read t; do echo "# Test $t"; MAKECHECK=1 ./libwrap ../lib ./runtests -o $t; done'

    def __init__(self, *args, **kwargs):
        steps.ShellCommand.__init__(self, *args, **kwargs)
        self.tap = TapObserver()
        self.addLogObserver('stdio', self.tap)

    def evaluateCommand(self, cmd):
        if cmd.didFail():
            return util.FAILURE
        if self.tap.failed != 0:
            return util.FAILURE
        return util.SUCCESS

    def createSummary(self, log):
        summary = 'passed %d\nfailed %d\n' % (self.tap.passed, self.tap.failed)
        self.addCompleteLog('summary', summary)

#
# Build factories
#

def scheduler_is_gerrit(step):
    return step.getProperty('scheduler').startswith('gerrit')

class Make(util.BuildFactory):
    def __init__(self, checking=None, debug=None, kmod=None, sysname=None,
                 transarc=None, pam=None, with_=None, cf=None, make=None, test=False, test_verbose=False,
                 satool=None):
        util.BuildFactory.__init__(self)
        timeout = 3600

        self.addStep(steps.ShellCommand(
            name='sleep', command=['sleep', settings.build_delay], doStepIf=scheduler_is_gerrit))

        self.addStep(steps.Gerrit(
            repourl=REPO, mode='full', method='fresh', retryFetch=True, timeout=timeout,
            locks=[gerrit_lock.access('counting', gerrit_lock_count)]))

        self.addStep(steps.ShellCommand(
            name='git show', command=['git', 'log', '-n', '1', '--stat']))

        self.addStep(steps.ShellCommand(
            name='git gc', command=['git', 'gc', '--auto']))

        self.addStep(steps.ShellCommand(
            name='regen.sh', command=['/bin/sh', 'regen.sh']))

        if cf is None:
            cf = [
                '--enable-supergroups',
                '--enable-namei-fileserver',
                '--enable-pthreaded-ubik',
                '--enable-pthreaded-bos',
            ]
        if checking is not None:
            if checking:
                cf.append('--enable-checking')
            else:
                cf.append('--disable-checking')
        if debug is not None:
            if debug:
                cf.extend(['--enable-debug', '--enable-debug-kernel'])
            else:
                cf.extend(['--disable-debug', '--disable-debug-kernel'])
        if transarc is not None:
            if transarc:
                cf.append('--enable-transarc-paths')
            else:
                cf.append('--disable-transarc-paths')
        if pam is not None:
            if pam:
                cf.append('--enable-pam')
            else:
                cf.append('--disable-pam')
        if kmod is not None:
            if kmod:
                cf.append('--enable-kernel-module')
            else:
                cf.append('--disable-kernel-module')
        if sysname:
            cf.append('--with-afs-sysname=%s' % (sysname,))
        if with_ is not None:
            for n,v in with_:
                cf.append('--with-%s=%s' % (n,v))

        if satool == "infer":
            cf.append('--without-swig')

        configcmd = ['./configure']

        if satool == "scanbuild":
            # prefix scan-build on the configure step since scan-build sets some compiler
            # related environment variables
            configcmd = ['scan-build', '-sarif', '-o', '../saout/tooloutput'] + configcmd

        if satool is not None:
            # Create directories to be used by static analysis tools
            self.addStep(steps.RemoveDirectory(dir='saout', hideStepIf=True, haltOnFailure=False, flunkOnFailure=False))
            self.addStep(steps.MakeDirectory(dir="saout", hideStepIf=True))
            self.addStep(steps.MakeDirectory(dir="saout/tooloutput", hideStepIf=True))
        self.addStep(
            steps.Configure(
                command=configcmd + cf,
                logfiles={'config.log': 'config.log'}))

        if make is None:
            make = ['make', '-j', '4', 'all']

        # prefix make with static analysis tools that monitor the build
        if satool == "scanbuild":
            make = ['scan-build', '-sarif', '-o', '../saout/tooloutput' ] + make
        if satool == "infer":
            make = ['infer', '-o', '../saout/tooloutput', '--'] + make

        self.addStep(steps.Compile(command=make))

        if test:
            if test_verbose:
                self.addStep(BuildTests())
                self.addStep(VerboseRunTests())
            else:
                self.addStep(RunTests())

        if satool is not None:
            # Perform static anlysis post compile processing
            if satool == "cppcheck":
                self.addStep(steps.ShellCommand(name="cppcheck",
                        command=['cppcheck',
                                 '--xml',
                                 '--enable=all',
                                 '--cppcheck-build-dir=../saout/tooloutput/builddir',
                                 '--output-file=../saout/tooloutput/cppcheck.xml',
                                 '.']))

            # Retrieve baseline static analysis information
            self.addStep(steps.FileDownload(mastersrc=util.Interpolate('~/sascan/' + satool + '/base-%(prop:branch)s.json'),
                                            workerdest=util.Interpolate('../saout/base-%(prop:branch)s.json'),
                                            haltOnFailure=False,
                                            flunkOnFailure=False,
                                            hideStepIf=True))
            self.addStep(steps.FileDownload(mastersrc=util.Interpolate('~/sascan/' + satool + '/last-%(prop:branch)s.txt'),
                                            workerdest=util.Interpolate('../saout/last-%(prop:branch)s.txt'),
                                            haltOnFailure=False,
                                            flunkOnFailure=False,
                                            hideStepIf=True))

            sa_postproc_logfiles = {
                satool + ".json": "../saout/%s.json" % (satool, ),
                satool + ".txt": "../saout/%s.txt" % (satool, )
            }

            if satool == "infer":
                sa_postproc_logfiles["infer_report.txt"] = "../saout/infer_report.txt"

            self.addStep(steps.ShellCommand(name='%s postprocess' % satool,
                    command=['sa_postproc', 'summary', satool, '../saout'],
                    logfiles=sa_postproc_logfiles))

            # Store baseline static anlysis information if building master or
            # stable branch

            self.addStep(steps.FileUpload(workersrc=util.Interpolate('../saout/base-%(prop:branch)s.json'),
                                          masterdest=util.Interpolate('~/sascan/' + satool + '/base-%(prop:branch)s.json'),
                                          hideStepIf=True,
                                          doStepIf=build_is_branch))
            self.addStep(steps.FileUpload(workersrc=util.Interpolate('../saout/lastreport-%(prop:branch)s.txt'),
                                          masterdest=util.Interpolate('~/sascan/' + satool + '/last-%(prop:branch)s.txt'),
                                          hideStepIf=True,
                                          doStepIf=build_is_branch))

class VirtRunBuild(util.BuildFactory):
    def __init__(self, linux='rc', test=True):
        util.BuildFactory.__init__(self)
        build = [
            'virt-run-build.sh',
            '--branch', util.Property('branch', default='master'),
            '--linux', linux,
        ]
        if test:
            build.append('--smoke-test')
        self.addStep(steps.ShellCommand(name='virt-run-build', command=build))

class WinBuild(util.BuildFactory):
    def __init__(self, arch, variant):
        util.BuildFactory.__init__(self)
        timeout = 3600

        self.addStep(steps.ShellCommand(
            name='sleep', command=['ping', '-n', settings.build_delay, 'localhost'], doStepIf=scheduler_is_gerrit))

        self.addStep(steps.Gerrit(
            repourl=REPO, mode='full', method='fresh', retryFetch=True, timeout=timeout,
            locks=[gerrit_lock.access('counting', gerrit_lock_count)]))

        self.addStep(steps.ShellCommand(
            name='git show', command=['git', 'log', '-n', '1', '--stat']))

        self.addStep(steps.ShellCommand(
            name='git gc', command=['git', 'gc', '--auto']))

        self.addStep(steps.ShellCommand(
            name='build-openafs', command=['build-openafs.cmd', arch, variant]))

#
# Support functions for builders
#

def verify_branches(branches, default=None):
    if not default:
        default = BRANCHES
    if not branches:
        branches = []
    elif branches is True:
        branches = default
    elif isinstance(branches, str):
        branches = [branches]
    for branch in branches:
        if not branch in BRANCHES:
            raise ValueError('Unknown branch name: %s' % branch)
    return branches

def add_builder(name, factory=None, worker=None, workers=None,
                gerrit=False, nightly=False, **kwargs):
    if name is None:
        raise ValueError('builder requires a name')
    if name in force_builders:
        raise ValueError('builder "%s" already defined' % (name))
    if factory is None:
        factory = Make()
    if worker is None:
        worker = name # default to the builder name
    if workers is None:
        workers = [worker] # default is one worker
    gerrit = verify_branches(gerrit, ALL)
    nightly = verify_branches(nightly, ACTIVE)

    # Warn about workers missing in the passwords.ini file.
    # Allow the configuration to load without them, which
    # is helpful for testing.

    missing = list(set(workers) - WORKERNAMES)
    available = list(set(workers) & WORKERNAMES)
    if missing:
        for m in missing:
            print('WARNING: Worker "%s" is missing in passwords.ini' % m)
    if not available:
        print('WARNING: No workers for builder "%s"' % name)
        return

    # Save branch and worker names for adding schedulers below.
    force_builders[name] = dict(workers=workers, gerrit=gerrit, nightly=nightly)

    c['builders'].append(util.BuilderConfig(
        name=name,
        workernames=workers,
        factory=factory,
        canStartBuild=util.enforceChosenWorker, # for force build
        **kwargs)
    )

def add_gerrit_dev(name, worker=None, **kwargs):
    if worker is None:
        worker = name
    add_builder('gerrit-dev-' + name, worker=worker, gerrit=DEV, **kwargs)

def add_gerrit_stable(name, worker=None, **kwargs):
    if worker is None:
        worker = name
    add_builder('gerrit-stable-' + name, worker=worker, gerrit=STABLE, **kwargs)

def add_gerrit_oldstable(name, worker=None, **kwargs):
    if worker is None:
        worker = name
    add_builder('gerrit-oldstable-' + name, worker=worker, gerrit=OLDSTABLE, **kwargs)

def add_nightly_dev(name, worker=None, **kwargs):
    if worker is None:
        worker = name
    add_builder('nightly-dev-' + name, worker=worker, nightly=DEV, **kwargs)

def add_nightly_stable(name, worker=None, **kwargs):
    if worker is None:
        worker = name
    add_builder('nightly-stable-' + name, worker=worker, nightly=STABLE, **kwargs)

def add_parked_builder(name, worker=None, **kwargs):
    if worker is None:
        worker = name
    add_builder('parked-' + name, worker=worker, **kwargs)

#
# Support functions for schedulers
#

def scheduled(scheduler, branch):
    """Builder names assigned to given branch above."""
    builders = []
    for name, info in force_builders.items():
        if branch in info[scheduler]:
            builders.append(name)
    return builders

def add_gerrit_scheduler(branch):
    if not branch in BRANCHES:
        raise ValueError('Unknown branch name: %s' % branch)
    c['schedulers'].append(schedulers.SingleBranchScheduler(
        name='gerrit-' + branch,
        change_filter=util.ChangeFilter(
            project='openafs',
            branch_re='^{0}/.*'.format(branch),
        ),
        treeStableTimer=None, # Schedule immediately to build all changes.
        builderNames=scheduled('gerrit', branch),
    ))

def add_nightly_scheduler(branch, hour, minute):
    if not branch in BRANCHES:
        raise ValueError('Unknown branch name: %s' % branch)
    c['schedulers'].append(schedulers.Nightly(
        name='nightly-' + branch,
        codebases={'':{'repository':REPO, 'branch':branch}},
        builderNames=scheduled('nightly', branch),
        hour=hour, minute=minute,
    ))

def add_force_scheduler(builder, defaultbranch='master'):
    workers = force_builders[builder]['workers']
    c['schedulers'].append(schedulers.ForceScheduler(
        name='force-'+builder,
        buttonName='Force build',
        label='Force build '+builder,
        builderNames=[builder],
        reason=util.StringParameter(
            name='reason',
            label='Reason:',
            default='force build',
            required=True,
            size=80,
        ),
        codebases=[
            util.CodebaseParameter(
                '',
                label='Repository',
                # Generate just the branch entry in the form, but revision,
                # repository, and project are needed by buildbot scheduling
                # system so we need to pass an empty value ("") for those.
                # Note: branch value may be a gerrit change id branch.
                branch=util.StringParameter(
                    name='branch',
                    label='Branch:',
                    default=defaultbranch,
                    required=True,
                    size=80,
                ),
                revision=util.FixedParameter(name="revision", default=""),
                repository=util.FixedParameter(name="repository", default=""),
                project=util.FixedParameter(name="project", default=""),
            ),
        ],
        properties=[
            util.WorkerChoiceParameter(
                label='Worker:',
                default=workers[0],
                choices=workers,
            ),
        ],
    ))

def add_forcegerrit_scheduler(gerritserver=None,
                              gerritport=None,
                              username=None,
                              identity_file=None,
                              gerriturl=None,
                              branchbuilders=None):
    c['schedulers'].append(forcegerritbuild.ForceGerritBuild(
            gerritserver=gerritserver,
            gerritport=gerritport,
            username=username,
            identity_file=identity_file,
            gerriturl=gerriturl,
            name='ForceGerritBuild',
            branchbuilders=branchbuilders,
            reason=util.StringParameter(
                name='reason',
                label='Reason',
                default='ForceGerritBuild',
                required=True,
                size=80),
            codebases=[
                util.CodebaseParameter(
                    '',
                    branch=util.FixedParameter(name="branch", default=""),
                    revision=util.FixedParameter(name="revision", default=""),
                    repository=util.FixedParameter(name="repository", default=""),
                    project=util.FixedParameter(name="project", default=""),
                )
            ],
            properties=[
                    util.StringParameter(
                        name="changenumber",
                        label="Gerrit Change#",
                        default="", size=40, regex=r'^\d+$',
                        required=True),
                    util.StringParameter(
                        name="patchsetnumber",
                        label="Gerrit patchset# (defaults to latest)",
                        default="", size=40, regex=r'^(\d*)$'),
            ]
        ))

#
# Support functions for buildbot services
#

def gerrit_summary_callback(buildInfoList, results, status, arg):
    def report_build_status(buildlist, finalstatus=None):
        for info in buildlist:
            msg = "    Builder %(name)s %(resultText)s (%(text)s)" % info
            if settings.buildbotURL:
                link = info.get('url', None)
                if link:
                    msg += " - " + link
            if finalstatus:
                msg += "\n       Final build status %(resultText)s" % finalstatus[info['name']]
            msg += "."
            yield msg

    msgs = [settings.title, settings.buildbotURL]

    # sort buildinfo by builder and completed build time
    # we want to get the final result of any particular builder
    # in case there was a retry that ended up with a successful build
    buildInfoList.sort(key=lambda bi: (bi['name'],bi['build']['complete_at']))
    builderFinalStatus = dict()
    for buildInfo in buildInfoList:
        builderFinalStatus[buildInfo['name']] = buildInfo

    # Possible results: SUCCESS WARNINGS FAILURE SKIPPED EXCEPTION RETRY CANCELLED
    successfulBuilds = [bi for bi in builderFinalStatus.values() if bi['result'] == util.SUCCESS]
    failedBuilds = [bi for bi in builderFinalStatus.values() if bi['result'] != util.SUCCESS]

    # typically retries or interrupted builds
    restartedBuilds = [bi for bi in buildInfoList if bi not in successfulBuilds and bi not in failedBuilds]

    msgs.append("Final Build Status (failed %d succeeded %d):" % (len(failedBuilds), len(successfulBuilds)))

    if len(failedBuilds) > 0:
        msgs.append("\n Failed Builds:")
        msgs.extend(report_build_status(failedBuilds))

    if len(successfulBuilds) > 0:
        msgs.append("\n Successful Builds:")
        msgs.extend(report_build_status(successfulBuilds))

    if len(restartedBuilds) > 0:
        msgs.append("\nBuilds that were restarted:")
        msgs.extend(report_build_status(restartedBuilds, finalstatus=builderFinalStatus))

    message = '\n\n'.join(msgs)
    if len(successfulBuilds) != 0 and len(failedBuilds) == 0:
        verified = 1
    else:
        verified = 0
    return dict(message=message,
                labels={'Verified': verified})

####### PID FILE

# Create a pid file in a tmp or run directory.  This is a workaround for the
# twistd.pid file, which is not placed in a run directory, so can be stale
# after a reboot.  The BUILDBOT_PIDFILE env var is used to conditionally create
# the buildbot pid file to avoid creating a false pid file when running
# buildbot checkconfig. Example start command:
#
#    BUILDBOT_PIDFILE=/tmp/mybuildbot.pid buildbot start master/mybuildbot
#
pidfile = os.environ.get('BUILDBOT_PIDFILE', None)
if pidfile:
    with open(pidfile, 'w') as f:
        f.write('%d\n' % os.getpid())
{% endraw %}
